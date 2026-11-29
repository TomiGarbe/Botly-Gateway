"""Core service endpoints for WhatsApp (Meta) templates: whatsapp-templates-v1."""
from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import ValidationError

from app.models.whatsapp_templates import (
    TEMPLATE_LANGUAGE_PATTERN,
    TEMPLATE_NAME_PATTERN,
    TEMPLATES_CONTRACT_VERSION,
    TemplateCreateRequest,
)
from app.services.canonical_outbound import CanonicalOutboundError, resolve_channel_record
from app.services.connection_registry import get_connection_registry
from app.services.credential_manager import get_credential_manager
from app.services.waba_ownership import WABA_SHARED_ACROSS_CLIENTS, waba_is_shared_across_clients
from app.services.whatsapp_templates import TemplateError, get_whatsapp_template_service

router = APIRouter(prefix="/v2/channels", tags=["whatsapp-templates"])

_STATUS_FILTERS = {"pending", "approved", "rejected", "paused", "disabled", "in_appeal", "pending_deletion", "deleted", "limit_exceeded"}


def _error(status_code: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message, **extra})


def _resolve_instance(request: Request, channel_id: str, version: str | None) -> str:
    """The Meta WhatsApp runtime of a Core channel, authenticated as a Core service."""
    if version != TEMPLATES_CONTRACT_VERSION:
        raise _error(400, "unsupported_contract_version", f"X-Botly-Contract-Version must be {TEMPLATES_CONTRACT_VERSION}.")
    if getattr(request.state, "auth_method", None) not in {"instance_api_key", "gateway_api_key"}:
        raise _error(403, "service_authentication_required", "Service authentication required.")
    try:
        record = resolve_channel_record(
            get_connection_registry(),
            channel_id=channel_id,
            authenticated_instance=getattr(request.state, "auth_instance", None),
        )
    except CanonicalOutboundError as exc:
        raise _error(exc.status_code, exc.code, str(exc)) from exc
    provider = str(record.get("provider_id") or "").strip().lower()
    channel_type = str(record.get("channel_id") or "").strip().lower()
    runtime_name = str(record.get("legacy_name") or "").strip()
    if (provider, channel_type) != ("meta", "whatsapp"):
        raise _error(422, "provider_not_supported",
                     "Las plantillas sólo existen en canales de WhatsApp de Meta (API oficial).")
    if not runtime_name:
        raise _error(422, "provider_credentials_missing", "El canal no tiene una instancia de WhatsApp asociada.")
    info = get_credential_manager().get_official_credentials_info(runtime_name)
    waba_id = str(getattr(info, "business_account_id", "") or "").strip()
    if waba_id and waba_is_shared_across_clients(waba_id):
        raise _error(409, WABA_SHARED_ACROSS_CLIENTS,
                     "La cuenta de WhatsApp Business de este canal está vinculada a más de un cliente; "
                     "las plantillas quedan bloqueadas hasta resolverlo.")
    return runtime_name


def _template_error(exc: TemplateError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail())


@router.post("/{channel_id}/templates", status_code=201)
async def create_template(channel_id: str, request: Request,
                          version: str | None = Header(default=None, alias="X-Botly-Contract-Version")):
    instance = _resolve_instance(request, channel_id, version)
    try:
        body = TemplateCreateRequest.model_validate(await request.json())
    except ValidationError as exc:
        errors = [{"loc": [str(part) for part in error.get("loc", ())], "msg": str(error.get("msg") or "")} for error in exc.errors()]
        raise _error(422, "template_invalid", "La plantilla no es válida.", errors=errors[:10]) from exc
    except ValueError as exc:
        raise _error(422, "template_invalid", "El cuerpo no es JSON válido.") from exc
    try:
        return {"template": await get_whatsapp_template_service().create(instance, body)}
    except TemplateError as exc:
        raise _template_error(exc) from exc


@router.get("/{channel_id}/templates")
async def list_templates(
    channel_id: str,
    request: Request,
    status: str | None = Query(default=None),
    name: str | None = Query(default=None),
    limit: str = Query(default="50"),
    after: str | None = Query(default=None),
    version: str | None = Header(default=None, alias="X-Botly-Contract-Version"),
):
    instance = _resolve_instance(request, channel_id, version)
    if status is not None and status not in _STATUS_FILTERS:
        raise _error(422, "template_invalid", "Filtro de estado no válido.")
    if not (limit.isascii() and limit.isdigit() and 1 <= int(limit) <= 100):
        raise _error(422, "template_invalid", "limit debe estar entre 1 y 100.")
    if after is not None and not (0 < len(after) <= 1024):
        raise _error(422, "template_invalid", "Cursor no válido.")
    if name is not None:
        _require_name(name)
    try:
        return await get_whatsapp_template_service().list_templates(instance, status=status, name=name, limit=int(limit), after=after)
    except TemplateError as exc:
        raise _template_error(exc) from exc


@router.get("/{channel_id}/templates/{name}")
async def get_template(
    channel_id: str,
    name: str,
    request: Request,
    language: str = Query(default=""),
    version: str | None = Header(default=None, alias="X-Botly-Contract-Version"),
):
    instance = _resolve_instance(request, channel_id, version)
    _require_name(name)
    if not re.fullmatch(TEMPLATE_LANGUAGE_PATTERN, language):
        raise _error(422, "template_invalid", "Idioma de plantilla no válido.")
    try:
        return {"template": await get_whatsapp_template_service().get(instance, name=name, language=language)}
    except TemplateError as exc:
        raise _template_error(exc) from exc


@router.delete("/{channel_id}/templates/{name}")
async def delete_template(
    channel_id: str,
    name: str,
    request: Request,
    template_id: str | None = Query(default=None, alias="templateId"),
    version: str | None = Header(default=None, alias="X-Botly-Contract-Version"),
):
    instance = _resolve_instance(request, channel_id, version)
    _require_name(name)
    if template_id is not None and not re.fullmatch(r"[0-9]{1,32}", template_id):
        raise _error(422, "template_invalid", "templateId no válido.")
    try:
        return await get_whatsapp_template_service().delete(instance, name=name, template_id=template_id)
    except TemplateError as exc:
        raise _template_error(exc) from exc


def _require_name(name: str) -> None:
    if not re.fullmatch(TEMPLATE_NAME_PATTERN, name):
        raise _error(422, "template_invalid", "Nombre de plantilla no válido.")
