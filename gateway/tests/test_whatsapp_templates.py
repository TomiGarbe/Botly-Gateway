"""WhatsApp (Meta) templates: whatsapp-templates-v1. Every Graph response is simulated."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import app.middleware.auth as auth_middleware
from app.main import app
from app.models.canonical_outbound import CanonicalOutboundMessage
from app.models.whatsapp_templates import TemplateCreateRequest
from app.platforms.meta import MetaPlatformError
from app.providers.registry import ProviderRegistry
from app.providers.whatsapp_official import OfficialWhatsAppProvider
from app.routers import meta_webhook
from app.routers import whatsapp_templates as templates_router
from app.services import credential_manager
from app.services.canonical_outbound import CanonicalOutboundError, CanonicalOutboundService
from app.services.outbound_provider_attempts import OutboundProviderAttemptStore
from app.services.whatsapp_templates import TemplateError, WhatsAppTemplateService

CHANNEL_ID = str(uuid4())
VERSION = {"X-Botly-Contract-Version": "whatsapp-templates-v1"}


# --- Fakes -----------------------------------------------------------------

class _Registry:
    def __init__(self, *, provider: str = "meta", channel_type: str = "whatsapp", channel_id: str | None = None) -> None:
        binding = {"channelId": channel_id} if channel_id else {}
        self.record = {"id": "connection-1", "legacy_name": "cloud_runtime", "provider_id": provider,
                       "channel_id": channel_type, "core_channel": binding}

    def connection_record(self, name: str):
        return self.record if name == "cloud_runtime" else None

    def connection_records(self):
        return [self.record]


class _Credentials:
    def __init__(self, *, waba: str = "waba_1", token: str | None = "secret-token") -> None:
        self._waba = waba
        self._token = token

    def get_official_credentials_info(self, instance_name: str):
        assert instance_name == "cloud_runtime"
        return SimpleNamespace(business_account_id=self._waba, phone_number_id="phone_1")

    def get_official_access_token(self, instance_name: str):
        return self._token


class _Platform:
    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    async def request(self, method: str, path: str, **kwargs):
        self.calls.append({"method": method, "path": path, **kwargs})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _meta_error(code: int, *, subcode: int | None = None, status: int = 400, user_msg: str | None = None) -> MetaPlatformError:
    return MetaPlatformError("Meta error", status_code=status,
                             detail={"message": "Meta error", "code": code, "error_subcode": subcode, "error_user_msg": user_msg})


def _create_request(**overrides) -> TemplateCreateRequest:
    return TemplateCreateRequest.model_validate({
        "name": "botly_fu_7f3a2c", "language": "es_AR", "category": "UTILITY",
        "body": {"text": "Hola {{1}}, tu control es el {{2}}.", "examples": ["Ana", "15/12"]},
        "footer": "Respondé BAJA para no recibir más.",
        "buttons": [{"type": "quick_reply", "text": "Sí"}, {"type": "quick_reply", "text": "Dar de baja"}],
        **overrides,
    })


# --- Create request validation ---------------------------------------------

@pytest.mark.parametrize("body", [
    {"text": "Hola {{2}}", "examples": ["Ana"]},                 # not starting at 1
    {"text": "Hola {{1}} {{3}}", "examples": ["a", "b"]},        # not consecutive
    {"text": "Hola {{nombre}}", "examples": ["Ana"]},            # named variable
    {"text": "Hola {{1}}", "examples": []},                      # missing example
    {"text": "Hola {{1}", "examples": ["Ana"]},                  # unbalanced
])
def test_create_request_rejects_bad_variables(body) -> None:
    with pytest.raises(ValidationError):
        _create_request(body=body)


def test_create_request_rejects_footer_variables_and_bad_name() -> None:
    with pytest.raises(ValidationError):
        _create_request(footer="Hola {{1}}")
    with pytest.raises(ValidationError):
        _create_request(name="Botly-FU")
    with pytest.raises(ValidationError):
        _create_request(category="AUTHENTICATION")


# --- Management service ----------------------------------------------------

def test_create_posts_positional_template_to_the_channel_waba() -> None:
    platform = _Platform({"id": "998", "status": "PENDING", "category": "MARKETING"})
    service = WhatsAppTemplateService(credentials=_Credentials(), platform=platform)

    view = asyncio.run(service.create("cloud_runtime", _create_request()))

    call = platform.calls[0]
    assert (call["method"], call["path"]) == ("POST", "/waba_1/message_templates")
    assert call["headers"] == {"Authorization": "Bearer secret-token"}
    assert call["json"] == {
        "name": "botly_fu_7f3a2c", "language": "es_AR", "category": "UTILITY", "parameter_format": "positional",
        "components": [
            {"type": "BODY", "text": "Hola {{1}}, tu control es el {{2}}.", "example": {"body_text": [["Ana", "15/12"]]}},
            {"type": "FOOTER", "text": "Respondé BAJA para no recibir más."},
            {"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": "Sí"}, {"type": "QUICK_REPLY", "text": "Dar de baja"}]},
        ],
    }
    # The category is the one Meta assigned, not the requested one.
    assert view == {
        "id": "998", "name": "botly_fu_7f3a2c", "language": "es_AR", "status": "pending", "category": "marketing",
        "rejectedReason": None, "body": {"text": "Hola {{1}}, tu control es el {{2}}."},
        "footer": "Respondé BAJA para no recibir más.",
        "buttons": [{"type": "quick_reply", "text": "Sí"}, {"type": "quick_reply", "text": "Dar de baja"}],
    }


@pytest.mark.parametrize(("error", "status", "code"), [
    (_meta_error(100, subcode=2388024), 409, "template_already_exists"),
    (_meta_error(100, subcode=2388047, user_msg="El cuerpo tiene demasiadas variables."), 422, "template_rejected_by_provider"),
    (_meta_error(190, status=401), 422, "provider_auth_invalid"),
    (_meta_error(200, status=403), 422, "provider_permission_missing"),
    (_meta_error(80007), 429, "provider_rate_limited"),
    (MetaPlatformError("timeout", status_code=504), 504, "provider_unavailable"),
])
def test_create_translates_meta_errors(error, status, code) -> None:
    service = WhatsAppTemplateService(credentials=_Credentials(), platform=_Platform(error))

    with pytest.raises(TemplateError) as raised:
        asyncio.run(service.create("cloud_runtime", _create_request()))

    assert (raised.value.status_code, raised.value.code) == (status, code)
    if code == "template_rejected_by_provider":
        assert raised.value.detail()["providerMessage"] == "El cuerpo tiene demasiadas variables."
        assert raised.value.detail()["providerErrorSubcode"] == 2388047


def test_missing_waba_or_token_never_calls_meta() -> None:
    platform = _Platform()
    for credentials in (_Credentials(waba=""), _Credentials(token=None)):
        with pytest.raises(TemplateError) as raised:
            asyncio.run(WhatsAppTemplateService(credentials=credentials, platform=platform).create("cloud_runtime", _create_request()))
        assert raised.value.code == "provider_credentials_missing"
    assert platform.calls == []


def test_list_normalizes_templates_and_cursor() -> None:
    platform = _Platform({
        "data": [
            {"id": "1", "name": "a", "language": "es_AR", "status": "REJECTED", "category": "UTILITY", "rejected_reason": "INVALID_FORMAT",
             "components": [{"type": "BODY", "text": "Hola"}, {"type": "BUTTONS", "buttons": [{"type": "URL", "text": "Web"}]}]},
            {"id": "2", "name": "b", "language": "es_AR", "status": "FLAGGED", "category": "MARKETING", "rejected_reason": "NONE", "components": []},
        ],
        "paging": {"cursors": {"after": "CUR"}, "next": "https://graph.facebook.com/next"},
    })
    service = WhatsAppTemplateService(credentials=_Credentials(), platform=platform)

    result = asyncio.run(service.list_templates("cloud_runtime", status="rejected", limit=10))

    assert platform.calls[0]["params"] == {"fields": "id,name,language,status,category,rejected_reason,components", "limit": 10, "status": "REJECTED"}
    assert result["nextCursor"] == "CUR"
    assert [(t["status"], t["rejectedReason"], t["buttons"]) for t in result["templates"]] == [
        ("rejected", "INVALID_FORMAT", []), ("unknown", None, []),
    ]


def test_get_matches_exact_name_and_language_across_pages() -> None:
    platform = _Platform(
        {"data": [{"id": "1", "name": "botly_x_old", "language": "es_AR", "status": "APPROVED"},
                  {"id": "2", "name": "botly_x", "language": "en_US", "status": "APPROVED"}],
         "paging": {"cursors": {"after": "P2"}, "next": "n"}},
        {"data": [{"id": "3", "name": "botly_x", "language": "es_AR", "status": "APPROVED", "category": "UTILITY"}], "paging": {}},
    )
    service = WhatsAppTemplateService(credentials=_Credentials(), platform=platform)

    template = asyncio.run(service.get("cloud_runtime", name="botly_x", language="es_AR"))

    assert template["id"] == "3"
    assert platform.calls[1]["params"]["after"] == "P2"


def test_get_missing_template_is_404() -> None:
    service = WhatsAppTemplateService(credentials=_Credentials(), platform=_Platform({"data": []}))
    with pytest.raises(TemplateError) as raised:
        asyncio.run(service.get("cloud_runtime", name="botly_x", language="es_AR"))
    assert (raised.value.status_code, raised.value.code) == (404, "template_not_found")


def test_delete_one_version_or_all_languages() -> None:
    platform = _Platform({"success": True}, {"success": True}, _meta_error(100))
    service = WhatsAppTemplateService(credentials=_Credentials(), platform=platform)

    assert asyncio.run(service.delete("cloud_runtime", name="botly_x", template_id="77")) == {"deleted": True, "name": "botly_x", "templateId": "77"}
    asyncio.run(service.delete("cloud_runtime", name="botly_x"))
    assert [call["params"] for call in platform.calls] == [{"name": "botly_x", "hsm_id": "77"}, {"name": "botly_x"}]
    assert platform.calls[0]["method"] == "DELETE"
    with pytest.raises(TemplateError) as raised:
        asyncio.run(service.delete("cloud_runtime", name="botly_y"))
    assert raised.value.code == "template_not_found"


# --- Endpoints -------------------------------------------------------------

class _FakeService:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def create(self, instance, request):
        self.calls.append(("create", instance, request.name))
        return {"id": "998", "name": request.name, "status": "pending"}

    async def list_templates(self, instance, **kwargs):
        self.calls.append(("list", instance, kwargs))
        return {"templates": [], "nextCursor": None}

    async def get(self, instance, **kwargs):
        self.calls.append(("get", instance, kwargs))
        raise TemplateError("La plantilla no existe.", status_code=404, code="template_not_found")

    async def delete(self, instance, **kwargs):
        self.calls.append(("delete", instance, kwargs))
        return {"deleted": True, "name": kwargs["name"], "templateId": kwargs["template_id"]}


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(auth_middleware, "get_settings", lambda: SimpleNamespace(gateway_api_key="global-token"))
    monkeypatch.setattr(auth_middleware, "authenticate_instance_token",
                        lambda token: {"instance": "cloud_runtime"} if token == "instance-token" else None)
    registry = _Registry(channel_id=CHANNEL_ID)
    service = _FakeService()
    monkeypatch.setattr(templates_router, "get_connection_registry", lambda: registry)
    monkeypatch.setattr(templates_router, "get_whatsapp_template_service", lambda: service)
    return SimpleNamespace(client=TestClient(app), registry=registry, service=service,
                           auth={"Authorization": "Bearer instance-token", **VERSION})


def _create_body() -> dict:
    return _create_request().model_dump()


def test_endpoint_creates_with_the_channel_instance_key(api) -> None:
    response = api.client.post(f"/v2/channels/{CHANNEL_ID}/templates", json=_create_body(), headers=api.auth)

    assert response.status_code == 201
    assert response.json() == {"template": {"id": "998", "name": "botly_fu_7f3a2c", "status": "pending"}}
    assert api.service.calls == [("create", "cloud_runtime", "botly_fu_7f3a2c")]


def test_endpoint_requires_version_service_auth_and_matching_channel(api) -> None:
    url = f"/v2/channels/{CHANNEL_ID}/templates"
    assert api.client.get(url, headers={"Authorization": "Bearer instance-token"}).json()["detail"]["code"] == "unsupported_contract_version"
    assert api.client.get(url, headers=VERSION).status_code == 401
    other = api.client.get(f"/v2/channels/{uuid4()}/templates", headers=api.auth)
    assert (other.status_code, other.json()["detail"]["code"]) == (409, "channel_connection_mismatch")
    assert api.service.calls == []


def test_endpoint_rejects_evolution_channels_clearly(api) -> None:
    api.registry.record["provider_id"] = "evolution"

    response = api.client.post(f"/v2/channels/{CHANNEL_ID}/templates", json=_create_body(), headers=api.auth)

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "provider_not_supported"
    assert api.service.calls == []


def test_endpoint_reports_invalid_templates_with_contract_code(api) -> None:
    body = {**_create_body(), "body": {"text": "Hola {{1}}", "examples": []}}

    response = api.client.post(f"/v2/channels/{CHANNEL_ID}/templates", json=body, headers=api.auth)

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "template_invalid"
    assert api.service.calls == []


def test_endpoint_get_list_delete(api) -> None:
    base = f"/v2/channels/{CHANNEL_ID}/templates"
    missing = api.client.get(f"{base}/botly_x", params={"language": "es_AR"}, headers=api.auth)
    assert (missing.status_code, missing.json()["detail"]["code"]) == (404, "template_not_found")
    assert api.client.get(f"{base}/botly_x", headers=api.auth).json()["detail"]["code"] == "template_invalid"
    assert api.client.get(base, params={"status": "approved", "limit": 5}, headers=api.auth).json() == {"templates": [], "nextCursor": None}
    deleted = api.client.delete(f"{base}/botly_x", params={"templateId": "77"}, headers=api.auth)
    assert deleted.json() == {"deleted": True, "name": "botly_x", "templateId": "77"}
    assert api.client.delete(f"{base}/botly_x", params={"templateId": "x"}, headers=api.auth).status_code == 422
    assert [call[0] for call in api.service.calls] == ["get", "list", "delete"]


# --- Canonical template send -------------------------------------------------

def _template_message(**template) -> CanonicalOutboundMessage:
    return CanonicalOutboundMessage.model_validate({
        "channel": {"id": CHANNEL_ID, "type": "whatsapp", "provider": "evolution"},
        "recipient": {"externalId": "5491122334455"},
        "message": {"kind": "template", "template": {
            "name": "botly_fu_7f3a2c", "language": "es_AR", "parameters": ["Ana", "15/12"],
            "buttons": [{"index": 1, "payload": "optout"}, {"index": 0, "payload": "fu:yes"}], **template}},
        "idempotencyKey": f"followup:{uuid4()}",
    })


def test_canonical_template_shape_is_strict() -> None:
    base = {"channel": {"id": CHANNEL_ID, "type": "whatsapp", "provider": "evolution"}, "recipient": {"externalId": "549"},
            "idempotencyKey": "k"}
    with pytest.raises(ValidationError):
        CanonicalOutboundMessage.model_validate({**base, "message": {"kind": "template"}})
    with pytest.raises(ValidationError):
        CanonicalOutboundMessage.model_validate({**base, "message": {"kind": "text", "content": "hola",
                                                                     "template": {"name": "a", "language": "es"}}})
    with pytest.raises(ValidationError):
        CanonicalOutboundMessage.model_validate({**base, "message": {"kind": "template", "content": "hola",
                                                                     "template": {"name": "a", "language": "es"}}})
    with pytest.raises(ValidationError):
        _template_message(buttons=[{"index": 0, "payload": "a"}, {"index": 0, "payload": "b"}])


class _TemplateSender:
    def __init__(self, error: Exception | None = None) -> None:
        self.sent: list[dict] = []
        self.error = error

    async def send_template(self, **kwargs):
        self.sent.append(kwargs)
        if self.error:
            raise self.error
        return {"ok": True, "messageId": "wamid.tpl"}

    async def send_text(self, **kwargs):
        raise self.error or AssertionError("unexpected text")


def _outbound(tmp_path, registry=None) -> CanonicalOutboundService:
    return CanonicalOutboundService(registry=registry or _Registry(), connection_manager=object(), connection_service=object(),
                                    provider_registry=ProviderRegistry(), attempt_store=OutboundProviderAttemptStore(tmp_path / "attempts.json"))


@pytest.fixture
def sender(monkeypatch):
    holder = SimpleNamespace(provider=_TemplateSender())
    import app.providers.whatsapp_official as official_module
    monkeypatch.setattr(official_module, "get_official_whatsapp_provider", lambda: holder.provider)
    return holder


def test_template_is_sent_through_cloud_api(tmp_path, sender) -> None:
    result = asyncio.run(_outbound(tmp_path).deliver(message=_template_message(), authenticated_instance="cloud_runtime"))

    assert result["providerMessageId"] == "wamid.tpl"
    assert sender.provider.sent == [{"instance_name": "cloud_runtime", "number": "5491122334455", "template": {
        "name": "botly_fu_7f3a2c", "language": {"code": "es_AR"},
        "components": [
            {"type": "body", "parameters": [{"type": "text", "text": "Ana"}, {"type": "text", "text": "15/12"}]},
            {"type": "button", "sub_type": "quick_reply", "index": "0", "parameters": [{"type": "payload", "payload": "fu:yes"}]},
            {"type": "button", "sub_type": "quick_reply", "index": "1", "parameters": [{"type": "payload", "payload": "optout"}]},
        ]}}]


def test_template_on_evolution_channel_is_rejected_before_any_send(tmp_path, sender) -> None:
    with pytest.raises(CanonicalOutboundError) as raised:
        asyncio.run(_outbound(tmp_path, _Registry(provider="evolution")).deliver(message=_template_message(), authenticated_instance="cloud_runtime"))

    assert (raised.value.status_code, raised.value.code) == (422, "provider_not_supported")
    assert sender.provider.sent == []


@pytest.mark.parametrize(("meta_code", "code"), [
    (132000, "template_parameter_mismatch"), (132001, "template_not_found"), (132015, "template_paused"),
    (132016, "template_disabled"), (131047, "reengagement_required"),
])
def test_template_send_errors_are_translated(tmp_path, sender, meta_code, code) -> None:
    sender.provider = _TemplateSender(error=_meta_error(meta_code))

    with pytest.raises(CanonicalOutboundError) as raised:
        asyncio.run(_outbound(tmp_path).deliver(message=_template_message(), authenticated_instance="cloud_runtime"))

    assert raised.value.status_code == 422
    assert raised.value.detail()["code"] == code
    assert raised.value.detail()["providerErrorCode"] == meta_code


def test_text_outside_the_window_reports_reengagement(tmp_path, sender) -> None:
    sender.provider = _TemplateSender(error=_meta_error(131047))
    message = CanonicalOutboundMessage.model_validate({
        "channel": {"id": CHANNEL_ID, "type": "whatsapp", "provider": "evolution"}, "recipient": {"externalId": "5491122334455"},
        "message": {"kind": "text", "content": "hola"}, "idempotencyKey": "k-text"})

    with pytest.raises(CanonicalOutboundError) as raised:
        asyncio.run(_outbound(tmp_path).deliver(message=message, authenticated_instance="cloud_runtime"))

    assert raised.value.code == "reengagement_required"


def test_official_provider_sends_template_payload_exactly() -> None:
    class Credentials:
        def get_official_credentials_info(self, name):
            return SimpleNamespace(phone_number_id="phone_1")

        def get_official_access_token(self, name):
            return "secret-token"

    platform = _Platform({"messages": [{"id": "wamid.tpl"}]})
    template = {"name": "botly_x", "language": {"code": "es_AR"}}

    result = asyncio.run(OfficialWhatsAppProvider(credentials=Credentials(), platform=platform)
                         .send_template(instance_name="cloud_runtime", number="549", template=template))

    assert platform.calls == [{"method": "POST", "path": "/phone_1/messages", "headers": {"Authorization": "Bearer secret-token"},
                               "json": {"messaging_product": "whatsapp", "to": "549", "type": "template", "template": template},
                               "log_response": True}]
    assert result["messageId"] == "wamid.tpl"


# --- Template webhooks -> Core ----------------------------------------------

def _post_meta(payload: dict):
    body = json.dumps(payload).encode("utf-8")
    signature = "sha256=" + hmac.new(b"app-secret", body, hashlib.sha256).hexdigest()
    return TestClient(app).post("/webhooks/meta", content=body, headers={"X-Hub-Signature-256": signature})


@pytest.fixture
def webhook(monkeypatch, tmp_path):
    settings = SimpleNamespace(meta_webhook_verify_token="v", meta_webhook_require_signature=True, meta_app_secret="app-secret",
                               instagram_app_secret="ig-secret", bot_webhook_max_queue=200, webhook_debug=False)
    monkeypatch.setattr(meta_webhook, "get_settings", lambda: settings)
    forward = AsyncMock()
    monkeypatch.setattr(meta_webhook, "_forward_to_instance_webhooks", forward)
    monkeypatch.setattr(credential_manager, "get_settings", lambda: SimpleNamespace(
        official_credentials_path=str(tmp_path / "credentials.json"), official_credentials_encryption_key="test-key"))
    manager = credential_manager.get_credential_manager()
    for instance, phone, waba in (("cloud_a", "phone_a", "waba_1"), ("cloud_b", "phone_b", "waba_1"), ("cloud_c", "phone_c", "waba_2")):
        manager.upsert_official_credentials(instance_name=instance, access_token="t", phone_number_id=phone, business_account_id=waba, source="test")
    return forward


def test_template_status_update_reaches_every_channel_of_the_waba(webhook, registered) -> None:
    payload = {"object": "whatsapp_business_account", "entry": [{"id": "waba_1", "time": 1764432000, "changes": [{
        "field": "message_template_status_update",
        "value": {"event": "REJECTED", "message_template_id": 998, "message_template_name": "botly_fu_7f3a2c",
                  "message_template_language": "es_AR", "reason": "INVALID_FORMAT",
                  "other_info": {"title": "Formato", "description": "Revisá las variables"}}}]}]}

    response = _post_meta(payload)

    assert response.status_code == 200
    assert response.json()["templates"] == 2
    events = [call.args[0] for call in webhook.await_args_list]
    assert [event["instance"] for event in events] == ["cloud_a", "cloud_b"]
    first = events[0]
    assert first["id"].startswith("tpl_") and first["id"] == events[1]["id"]
    assert {k: v for k, v in first.items() if k not in {"id", "instance"}} == {
        "type": "event", "subtype": "template_status", "messageType": "status",
        "eventType": "whatsapp.template.status_updated", "category": "business_event", "provider": "meta",
        "timestamp": 1764432000000,
        "template": {"id": "998", "name": "botly_fu_7f3a2c", "language": "es_AR", "status": "rejected",
                     "reason": "INVALID_FORMAT", "otherInfo": {"title": "Formato", "description": "Revisá las variables"}},
    }
    # Same delivery again: same id, so Core can deduplicate.
    _post_meta(payload)
    assert webhook.await_args_list[2].args[0]["id"] == first["id"]


def test_template_category_update_is_forwarded(webhook, registered) -> None:
    payload = {"object": "whatsapp_business_account", "entry": [{"id": "waba_2", "time": 1764432001, "changes": [{
        "field": "template_category_update",
        "value": {"message_template_id": 5, "message_template_name": "botly_x", "message_template_language": "es_AR",
                  "previous_category": "UTILITY", "new_category": "MARKETING"}}]}]}

    _post_meta(payload)

    (event,) = [call.args[0] for call in webhook.await_args_list]
    assert (event["instance"], event["subtype"], event["eventType"]) == ("cloud_c", "template_category", "whatsapp.template.category_updated")
    assert event["template"] == {"id": "5", "name": "botly_x", "language": "es_AR", "previousCategory": "utility", "newCategory": "marketing"}


def test_template_update_for_unknown_waba_is_not_forwarded(webhook, registered) -> None:
    payload = {"object": "whatsapp_business_account", "entry": [{"id": "waba_9", "changes": [{
        "field": "message_template_status_update", "value": {"event": "APPROVED", "message_template_id": 1}}]}]}

    response = _post_meta(payload)

    assert response.status_code == 200
    assert (response.json()["templates"], response.json()["unmapped"]) == (0, 1)
    webhook.assert_not_awaited()


# --- Review follow-ups -------------------------------------------------------

def test_placeholders_with_spaces_are_rejected() -> None:
    with pytest.raises(ValidationError):
        _create_request(body={"text": "Hola {{ 1 }}", "examples": ["Ana"]})


@pytest.mark.parametrize(("error", "status", "code"), [
    (_meta_error(100), 422, "template_invalid"),
    (MetaPlatformError("busy", status_code=429, detail={"message": "busy"}), 429, "provider_rate_limited"),
    (MetaPlatformError("down", status_code=502, detail={"message": "down"}), 502, "provider_unavailable"),
])
def test_list_translates_read_errors(error, status, code) -> None:
    service = WhatsAppTemplateService(credentials=_Credentials(), platform=_Platform(error))
    with pytest.raises(TemplateError) as raised:
        asyncio.run(service.list_templates("cloud_runtime", after="bad"))
    assert (raised.value.status_code, raised.value.code) == (status, code)


def test_endpoint_limit_errors_use_contract_shape(api) -> None:
    for limit in ("0", "101", "x"):
        response = api.client.get(f"/v2/channels/{CHANNEL_ID}/templates", params={"limit": limit}, headers=api.auth)
        assert (response.status_code, response.json()["detail"]["code"]) == (422, "template_invalid")


def test_browser_session_cannot_manage_templates(api, monkeypatch) -> None:
    monkeypatch.setattr(auth_middleware, "get_auth_service", lambda: SimpleNamespace(current_user=lambda cookie: {"email": "a@b"}))
    monkeypatch.setattr(auth_middleware, "reviewer_endpoint_allowed", lambda request: True)

    response = api.client.get(f"/v2/channels/{CHANNEL_ID}/templates", headers=VERSION)

    assert (response.status_code, response.json()["detail"]["code"]) == (403, "service_authentication_required")
    assert api.service.calls == []


def test_gateway_key_needs_a_unique_channel_binding(api) -> None:
    headers = {"x-api-key": "global-token", **VERSION}
    assert api.client.get(f"/v2/channels/{CHANNEL_ID}/templates", headers=headers).status_code == 200
    response = api.client.get(f"/v2/channels/{uuid4()}/templates", headers=headers)
    assert (response.status_code, response.json()["detail"]["code"]) == (409, "channel_binding_missing")


def test_instance_key_on_unbound_connection_reaches_only_its_own_instance(api) -> None:
    api.registry.record["core_channel"] = {}

    api.client.get(f"/v2/channels/{uuid4()}/templates", headers=api.auth)

    assert api.service.calls[0][1] == "cloud_runtime"


def test_endpoint_reports_missing_credentials(api, monkeypatch) -> None:
    service = WhatsAppTemplateService(credentials=_Credentials(token=None), platform=_Platform())
    monkeypatch.setattr(templates_router, "get_whatsapp_template_service", lambda: service)

    response = api.client.post(f"/v2/channels/{CHANNEL_ID}/templates", json=_create_body(), headers=api.auth)

    assert (response.status_code, response.json()["detail"]["code"]) == (422, "provider_credentials_missing")


def test_text_send_with_revoked_token_reports_auth(tmp_path, sender) -> None:
    sender.provider = _TemplateSender(error=_meta_error(190, status=401))
    message = CanonicalOutboundMessage.model_validate({
        "channel": {"id": CHANNEL_ID, "type": "whatsapp", "provider": "evolution"}, "recipient": {"externalId": "5491122334455"},
        "message": {"kind": "text", "content": "hola"}, "idempotencyKey": "k-auth"})

    with pytest.raises(CanonicalOutboundError) as raised:
        asyncio.run(_outbound(tmp_path).deliver(message=message, authenticated_instance="cloud_runtime"))

    assert (raised.value.status_code, raised.value.code) == (422, "provider_auth_invalid")


@pytest.fixture
def registered(monkeypatch):
    records = {name: {"id": name, "legacy_name": name, "provider_id": "meta", "channel_id": "whatsapp", "client_id": "client_1"}
               for name in ("cloud_a", "cloud_b", "cloud_c")}
    registry = SimpleNamespace(connection_record=lambda name: records.get(name), is_deleted_legacy_name=lambda name: True,
                               setup_records=lambda: [])
    from app.services import waba_ownership
    monkeypatch.setattr(waba_ownership, "get_connection_registry", lambda: registry)
    return records


def test_template_update_skips_removed_connections_and_counts_unmapped(webhook, registered) -> None:
    registered.pop("cloud_b")
    payload = {"object": "whatsapp_business_account", "entry": [
        {"id": "waba_1", "time": 1, "changes": [{"field": "message_template_status_update",
                                                  "value": {"event": "APPROVED", "message_template_id": 1}}]},
        {"id": "waba_9", "time": 1, "changes": [{"field": "message_template_status_update",
                                                  "value": {"event": "APPROVED", "message_template_id": 2}}]},
    ]}

    response = _post_meta(payload)

    assert (response.json()["templates"], response.json()["unmapped"]) == (1, 1)
    assert [call.args[0]["instance"] for call in webhook.await_args_list] == ["cloud_a"]


def test_template_quick_reply_tap_keeps_the_payload() -> None:
    data = meta_webhook._message_data({"from": "549", "id": "wamid.tap", "timestamp": "1", "type": "button",
                                       "button": {"payload": "optout", "text": "Dar de baja"}}, [])

    assert data["messageType"] == "interactiveResponseMessage"
    reply = data["message"]["interactiveResponseMessage"]
    assert reply["body"]["text"] == "Dar de baja"
    assert json.loads(reply["nativeFlowResponseMessage"]["paramsJson"]) == {"id": "optout", "title": "Dar de baja"}


# --- One WABA, one client ------------------------------------------------------

class _OwnershipCredentials:
    def __init__(self, links: dict[str, str]) -> None:
        self.links = links  # instance -> waba

    def find_instances_by_business_account_id(self, waba_id):
        return sorted(name for name, waba in self.links.items() if waba == waba_id)

    def get_official_credentials_info(self, name):
        waba = self.links.get(name)
        return SimpleNamespace(business_account_id=waba, phone_number_id="p") if waba else None


@pytest.fixture
def ownership(monkeypatch):
    from app.services import waba_ownership
    state = SimpleNamespace(
        records={"cloud_a": {"provider_id": "meta", "channel_id": "whatsapp", "client_id": "client_a"}},
        credentials=_OwnershipCredentials({"cloud_a": "waba_1"}),
    )
    state.deleted = {"cloud_gone"}
    state.setups = []
    monkeypatch.setattr(waba_ownership, "get_connection_registry",
                        lambda: SimpleNamespace(connection_record=lambda name: state.records.get(name),
                                                is_deleted_legacy_name=lambda name: name in state.deleted,
                                                setup_records=lambda: state.setups))
    monkeypatch.setattr(waba_ownership, "get_credential_manager", lambda: state.credentials)
    return state


def test_waba_of_another_client_cannot_be_linked(ownership) -> None:
    from app.services.waba_ownership import WabaAlreadyLinkedError, ensure_waba_available

    with pytest.raises(WabaAlreadyLinkedError) as raised:
        ensure_waba_available("waba_1", client_id="client_b", instance_name="cloud_new")
    assert raised.value.detail()["code"] == "waba_already_linked"
    assert "client_a" not in str(raised.value.detail()) and "cloud_a" not in str(raised.value.detail())
    # Same client, a reconnection of the same instance, or a different WABA are fine.
    ensure_waba_available("waba_1", client_id="client_a", instance_name="cloud_new")
    ensure_waba_available("waba_1", client_id="client_b", instance_name="cloud_a")
    ensure_waba_available("waba_2", client_id="client_b", instance_name="cloud_new")
    # Credentials of a deleted connection do not hold the WABA.
    ownership.records.clear()
    ownership.deleted.add("cloud_a")
    ensure_waba_available("waba_1", client_id="client_b", instance_name="cloud_new")


def test_legacy_instance_without_record_still_holds_its_waba(ownership, monkeypatch) -> None:
    from app.services import waba_ownership
    monkeypatch.setattr(waba_ownership, "_legacy_client_id", lambda: "client_legacy")
    ownership.records.clear()  # cloud_a has credentials but never got a registry record

    with pytest.raises(waba_ownership.WabaAlreadyLinkedError):
        waba_ownership.ensure_waba_available("waba_1", client_id="client_b", instance_name="cloud_new")
    waba_ownership.ensure_waba_available("waba_1", client_id="client_legacy", instance_name="cloud_new")


def test_signup_rechecks_the_waba_right_before_saving_credentials(ownership, monkeypatch) -> None:
    from app.routers import meta_signup

    async def run(**kwargs):
        # Another client linked the WABA while Meta was being called.
        ownership.records["cloud_a"]["client_id"] = "client_x"
        kwargs["before_persist"]("waba_1")
        raise AssertionError("credentials must not be saved")

    failed = []
    setups = SimpleNamespace(
        raw=lambda setup_id: {"id": setup_id, "client_id": "client_a", "provider_id": "meta", "state": "onboarding", "runtime_name": "cloud_new"},
        begin_meta_provisioning=lambda *args, **kwargs: None,
        mark_meta_failed=failed.append,
    )
    monkeypatch.setattr(auth_middleware, "get_settings", lambda: SimpleNamespace(gateway_api_key="global-token"))
    monkeypatch.setattr(meta_signup, "get_meta_onboarding_orchestrator", lambda: SimpleNamespace(run=run))
    monkeypatch.setattr(meta_signup, "get_connection_setup_service", lambda: setups)
    monkeypatch.setattr(meta_signup, "require_reviewer_client_access", lambda request, client_id: None)

    response = TestClient(app).post("/meta/signup/complete", headers={"x-api-key": "global-token"},
                                    json={"setup_id": "setup_1", "code": "oauth-code-123", "business_account_id": "waba_1"})

    assert (response.status_code, response.json()["detail"]["code"]) == (409, "waba_already_linked")
    assert failed == ["setup_1"]


def test_signup_rejects_waba_of_another_client_before_calling_meta(ownership, monkeypatch) -> None:
    from app.routers import meta_signup

    orchestrator = SimpleNamespace(run=AsyncMock())
    setups = SimpleNamespace(
        raw=lambda setup_id: {"id": setup_id, "client_id": "client_b", "provider_id": "meta", "state": "onboarding", "runtime_name": "cloud_new"},
        begin_meta_provisioning=AsyncMock(),
    )
    monkeypatch.setattr(auth_middleware, "get_settings", lambda: SimpleNamespace(gateway_api_key="global-token"))
    monkeypatch.setattr(meta_signup, "get_meta_onboarding_orchestrator", lambda: orchestrator)
    monkeypatch.setattr(meta_signup, "get_connection_setup_service", lambda: setups)
    monkeypatch.setattr(meta_signup, "require_reviewer_client_access", lambda request, client_id: None)

    response = TestClient(app).post("/meta/signup/complete", headers={"x-api-key": "global-token"},
                                    json={"setup_id": "setup_1", "code": "oauth-code-123", "business_account_id": "waba_1"})

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "waba_already_linked"
    assert "client_a" not in response.text
    orchestrator.run.assert_not_awaited()
    setups.begin_meta_provisioning.assert_not_called()


def test_manual_cloud_instance_rejects_waba_of_another_client(ownership, monkeypatch) -> None:
    from app.routers import instances

    create = AsyncMock()
    monkeypatch.setattr(auth_middleware, "get_settings", lambda: SimpleNamespace(gateway_api_key="global-token"))
    monkeypatch.setattr(instances, "get_feature_service", lambda: SimpleNamespace(connection_type_enabled=lambda kind: True))
    monkeypatch.setattr(instances._connection_manager, "create", create)
    from app.services import waba_ownership
    monkeypatch.setattr(waba_ownership, "_legacy_client_id", lambda: "client_legacy")

    response = TestClient(app).post("/instances/", headers={"x-api-key": "global-token"}, json={
        "instance_name": "cloud_new", "connection_type": "cloud", "token": "t", "phone_number_id": "p", "business_id": "waba_1"})

    assert (response.status_code, response.json()["detail"]["code"]) == (409, "waba_already_linked")
    create.assert_not_awaited()


def test_templates_blocked_on_a_waba_shared_by_two_clients(api, ownership, monkeypatch) -> None:
    ownership.records["cloud_runtime"] = {"provider_id": "meta", "channel_id": "whatsapp", "client_id": "client_b"}
    ownership.credentials.links["cloud_runtime"] = "waba_1"
    monkeypatch.setattr(templates_router, "get_credential_manager", lambda: ownership.credentials)

    response = api.client.get(f"/v2/channels/{CHANNEL_ID}/templates", headers=api.auth)

    assert (response.status_code, response.json()["detail"]["code"]) == (409, "waba_shared_across_clients")
    assert "client_a" not in response.text
    assert api.service.calls == []


def test_template_events_never_cross_clients(webhook, registered) -> None:
    registered["cloud_b"]["client_id"] = "client_2"
    payload = {"object": "whatsapp_business_account", "entry": [{"id": "waba_1", "time": 1, "changes": [{
        "field": "message_template_status_update", "value": {"event": "APPROVED", "message_template_id": 1}}]}]}

    response = _post_meta(payload)

    assert (response.json()["templates"], response.json()["unmapped"]) == (0, 0)
    webhook.assert_not_awaited()


def test_legacy_rows_without_provider_hold_their_waba(ownership, monkeypatch) -> None:
    from app.services import waba_ownership
    monkeypatch.setattr(waba_ownership, "_legacy_client_id", lambda: "client_legacy")
    ownership.records["cloud_a"] = {"legacy_name": "cloud_a", "client_id": "client_legacy"}  # migrated row: no provider_id

    with pytest.raises(waba_ownership.WabaAlreadyLinkedError):
        waba_ownership.ensure_waba_available("waba_1", client_id="client_b", instance_name="cloud_new")


def test_another_clients_setup_in_progress_holds_the_waba(ownership) -> None:
    from app.services import waba_ownership
    ownership.records.clear()
    ownership.deleted.add("cloud_a")
    ownership.setups.append({"provider_id": "meta", "state": "provisioning", "client_id": "client_x", "runtime_name": "cloud_x",
                             "external_resources": [{"kind": "meta_business_account", "identifier": "waba_1"}]})

    with pytest.raises(waba_ownership.WabaAlreadyLinkedError):
        waba_ownership.ensure_waba_available("waba_1", client_id="client_b", instance_name="cloud_new")
    # The setup itself, and a finished or failed one, do not block.
    waba_ownership.ensure_waba_available("waba_1", client_id="client_b", instance_name="cloud_x")
    ownership.setups[0]["state"] = "failed"
    waba_ownership.ensure_waba_available("waba_1", client_id="client_b", instance_name="cloud_new")
