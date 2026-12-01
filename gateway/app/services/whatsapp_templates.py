"""WhatsApp (Meta) message templates for Core: whatsapp-templates-v1.

The Gateway keeps no template state: Meta is the source of truth and Core owns
its ``whatsapp_templates`` table.  This module validates, translates and talks
to Graph with the WABA id and token stored for the channel's instance.
"""
from __future__ import annotations

from typing import Any

from app.core.logging import get_logger
from app.models.whatsapp_templates import TemplateCreateRequest
from app.platforms.meta import MetaPlatform, MetaPlatformError
from app.services.credential_manager import CredentialManager, get_credential_manager

logger = get_logger(__name__)

TEMPLATE_STATUSES = {
    "PENDING": "pending",
    "APPROVED": "approved",
    "REINSTATED": "approved",
    "REJECTED": "rejected",
    "PAUSED": "paused",
    "DISABLED": "disabled",
    "IN_APPEAL": "in_appeal",
    "PENDING_DELETION": "pending_deletion",
    "DELETED": "deleted",
    "LIMIT_EXCEEDED": "limit_exceeded",
}
TEMPLATE_CATEGORIES = {"UTILITY": "utility", "MARKETING": "marketing", "AUTHENTICATION": "authentication"}
_TEMPLATE_FIELDS = "id,name,language,status,category,rejected_reason,components"

# Meta error code -> (HTTP status, contract code).  Shared by template sends and management.
_SEND_ERRORS: dict[int, tuple[int, str]] = {
    132000: (422, "template_parameter_mismatch"),
    132001: (422, "template_not_found"),
    132005: (422, "template_text_too_long"),
    132007: (422, "template_policy_violation"),
    132012: (422, "template_parameter_format"),
    132015: (422, "template_paused"),
    132016: (422, "template_disabled"),
    131047: (422, "reengagement_required"),
}
_ACCOUNT_ERRORS: dict[int, tuple[int, str]] = {
    190: (422, "provider_auth_invalid"),
    10: (422, "provider_permission_missing"),
    200: (422, "provider_permission_missing"),
    4: (429, "provider_rate_limited"),
    80007: (429, "provider_rate_limited"),
    130429: (429, "provider_rate_limited"),
}
_ALREADY_EXISTS_SUBCODE = 2388024


class TemplateError(Exception):
    def __init__(self, message: str, *, status_code: int, code: str, provider: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.provider = provider or {}

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": str(self), **self.provider}


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value or "").strip()
    return int(text) if text.isdigit() else None


def provider_error_fields(exc: MetaPlatformError) -> dict[str, Any]:
    """Meta's error identifiers for Core; never tokens or request bodies."""
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    code = _int_or_none(detail.get("code"))
    if code is None:
        return {}
    message = str(detail.get("error_user_msg") or detail.get("message") or "")[:500] or None
    return {
        "providerErrorCode": code,
        "providerErrorSubcode": _int_or_none(detail.get("error_subcode")),
        "providerMessage": message,
    }


def translate_send_error(exc: MetaPlatformError) -> tuple[int, str] | None:
    """The contract code for a Meta send failure, or None to keep the generic one."""
    code = provider_error_fields(exc).get("providerErrorCode")
    if code is None:
        return None
    return _SEND_ERRORS.get(code) or _ACCOUNT_ERRORS.get(code)


def _management_error(exc: MetaPlatformError, *, operation: str) -> TemplateError:
    provider = provider_error_fields(exc)
    code = provider.get("providerErrorCode")
    if code in _ACCOUNT_ERRORS:
        status, contract_code = _ACCOUNT_ERRORS[code]
        return TemplateError("Meta rechazó la credencial o el permiso del canal.", status_code=status, code=contract_code, provider=provider)
    if code == 100 and operation == "create":
        if provider.get("providerErrorSubcode") == _ALREADY_EXISTS_SUBCODE:
            return TemplateError("Ya existe una plantilla con ese nombre e idioma.", status_code=409, code="template_already_exists", provider=provider)
        return TemplateError("Meta rechazó la plantilla.", status_code=422, code="template_rejected_by_provider", provider=provider)
    if code == 100 and operation == "delete":
        return TemplateError("La plantilla no existe.", status_code=404, code="template_not_found", provider=provider)
    if code == 100:
        return TemplateError("Meta rechazó los parámetros de la consulta.", status_code=422, code="template_invalid", provider=provider)
    if exc.status_code == 429:
        return TemplateError("Meta limitó las solicitudes.", status_code=429, code="provider_rate_limited", provider=provider)
    if exc.status_code >= 500 or exc.status_code in {408, 504}:
        return TemplateError("Meta no está disponible.", status_code=504 if exc.status_code == 504 else 502, code="provider_unavailable", provider=provider)
    if code is not None and 400 <= exc.status_code < 500:
        return TemplateError("Meta rechazó la operación.", status_code=422, code="template_rejected_by_provider", provider=provider)
    return TemplateError("Meta no está disponible.", status_code=502, code="provider_unavailable", provider=provider)


def template_view(item: dict[str, Any]) -> dict[str, Any]:
    components = [c for c in item.get("components") or [] if isinstance(c, dict)]
    body = next((c for c in components if str(c.get("type") or "").upper() == "BODY"), {})
    footer = next((c for c in components if str(c.get("type") or "").upper() == "FOOTER"), {})
    buttons_component = next((c for c in components if str(c.get("type") or "").upper() == "BUTTONS"), {})
    buttons = [
        {"type": "quick_reply", "text": str(button.get("text") or "")}
        for button in buttons_component.get("buttons") or []
        if isinstance(button, dict) and str(button.get("type") or "").upper() == "QUICK_REPLY"
    ]
    rejected = str(item.get("rejected_reason") or "").strip()
    return {
        "id": str(item.get("id") or "") or None,
        "name": str(item.get("name") or ""),
        "language": str(item.get("language") or ""),
        "status": TEMPLATE_STATUSES.get(str(item.get("status") or "").upper(), "unknown"),
        "category": TEMPLATE_CATEGORIES.get(str(item.get("category") or "").upper()),
        "rejectedReason": rejected if rejected and rejected.upper() != "NONE" else None,
        "body": {"text": str(body.get("text") or "")},
        "footer": str(footer.get("text") or "") or None,
        "buttons": buttons,
    }


def _meta_components(request: TemplateCreateRequest) -> list[dict[str, Any]]:
    body: dict[str, Any] = {"type": "BODY", "text": request.body.text}
    if request.body.examples:
        body["example"] = {"body_text": [list(request.body.examples)]}
    components = [body]
    if request.footer:
        components.append({"type": "FOOTER", "text": request.footer})
    if request.buttons:
        components.append({"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": b.text} for b in request.buttons]})
    return components


class WhatsAppTemplateService:
    """Template CRUD against ``/{waba_id}/message_templates`` for one Gateway instance."""

    def __init__(self, *, credentials: CredentialManager | None = None, platform: MetaPlatform | None = None) -> None:
        self._credentials = credentials or get_credential_manager()
        self._platform = platform or MetaPlatform()

    def _account(self, instance_name: str) -> tuple[str, dict[str, str]]:
        info = self._credentials.get_official_credentials_info(instance_name)
        token = self._credentials.get_official_access_token(instance_name) if info else None
        waba_id = str(getattr(info, "business_account_id", "") or "").strip()
        if not info or not waba_id or not token:
            raise TemplateError("El canal no tiene la cuenta de WhatsApp o el token guardados; reconectalo.",
                                status_code=422, code="provider_credentials_missing")
        return waba_id, {"Authorization": f"Bearer {token}"}

    async def _request(self, method: str, path: str, *, operation: str, headers: dict[str, str], **kwargs) -> Any:
        try:
            return await self._platform.request(method, path, headers=headers, **kwargs)
        except MetaPlatformError as exc:
            error = _management_error(exc, operation=operation)
            logger.warning("whatsapp_template_meta_error", operation=operation, code=error.code,
                           provider_error_code=error.provider.get("providerErrorCode"), status=exc.status_code)
            raise error from exc

    async def create(self, instance_name: str, request: TemplateCreateRequest) -> dict[str, Any]:
        waba_id, headers = self._account(instance_name)
        payload = {
            "name": request.name,
            "language": request.language,
            "category": request.category,
            "parameter_format": "positional",
            "components": _meta_components(request),
        }
        response = await self._request("POST", f"/{waba_id}/message_templates", operation="create", headers=headers, json=payload)
        if not isinstance(response, dict) or not str(response.get("id") or "").strip():
            raise TemplateError("Meta no devolvió el id de la plantilla.", status_code=502, code="provider_unavailable")
        logger.info("whatsapp_template_created", instance=instance_name, template_id=response.get("id"), status=response.get("status"))
        return template_view({
            "id": response.get("id"),
            "name": request.name,
            "language": request.language,
            "status": response.get("status") or "PENDING",
            "category": response.get("category") or request.category,
            "components": payload["components"],
        })

    async def list_templates(self, instance_name: str, *, status: str | None = None, name: str | None = None,
                   limit: int = 50, after: str | None = None) -> dict[str, Any]:
        waba_id, headers = self._account(instance_name)
        params: dict[str, Any] = {"fields": _TEMPLATE_FIELDS, "limit": limit}
        if status:
            params["status"] = status.upper()
        if name:
            params["name"] = name
        if after:
            params["after"] = after
        response = await self._request("GET", f"/{waba_id}/message_templates", operation="list", headers=headers, params=params)
        data = response.get("data") if isinstance(response, dict) and isinstance(response.get("data"), list) else []
        paging = response.get("paging") if isinstance(response, dict) and isinstance(response.get("paging"), dict) else {}
        cursors = paging.get("cursors") if isinstance(paging.get("cursors"), dict) else {}
        next_cursor = (str(cursors.get("after") or "") or None) if paging.get("next") else None
        return {"templates": [template_view(item) for item in data if isinstance(item, dict)], "nextCursor": next_cursor}

    async def get(self, instance_name: str, *, name: str, language: str) -> dict[str, Any]:
        after: str | None = None
        for _ in range(20):
            page = await self.list_templates(instance_name, name=name, limit=100, after=after)
            for template in page["templates"]:
                if template["name"] == name and template["language"] == language:
                    return template
            after = page["nextCursor"]
            if not after:
                break
        raise TemplateError("La plantilla no existe.", status_code=404, code="template_not_found")

    async def delete(self, instance_name: str, *, name: str, template_id: str | None = None) -> dict[str, Any]:
        waba_id, headers = self._account(instance_name)
        params: dict[str, Any] = {"name": name}
        if template_id:
            params["hsm_id"] = template_id
        response = await self._request("DELETE", f"/{waba_id}/message_templates", operation="delete", headers=headers, params=params)
        if isinstance(response, dict) and response.get("success") is False:
            raise TemplateError("Meta no confirmó el borrado.", status_code=502, code="provider_unavailable")
        logger.info("whatsapp_template_deleted", instance=instance_name, template_id=template_id)
        return {"deleted": True, "name": name, "templateId": template_id}


def get_whatsapp_template_service() -> WhatsAppTemplateService:
    return WhatsAppTemplateService()
