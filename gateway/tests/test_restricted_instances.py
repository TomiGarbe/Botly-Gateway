"""The DEV exception: a second limited key and a filtered webhook, with production untouched."""
from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.requests import Request
from starlette.responses import Response

import app.middleware.auth as auth_middleware
import app.services.restricted_instances as restricted
import app.services.webhook_delivery as webhook_delivery
from app.middleware.auth import AuthMiddleware
from app.models.canonical_outbound import CanonicalOutboundMessage
from app.routers.meta_webhook import _message_data
from app.routers.webhooks import _to_bot_payload
from app.services.canonical_outbound import CanonicalOutboundError, CanonicalOutboundService
from app.services.event_pipeline import process_incoming_webhook

ALLOWED = "5493516509296"
OTHER = "5491199999999"
DEV_KEY = "dev-key"


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    values = SimpleNamespace(
        restricted_key_sha256=hashlib.sha256(DEV_KEY.encode()).hexdigest(),
        restricted_key_instance="evolution_instance", restricted_recipients=ALLOWED,
        restricted_webhook_hosts="dev.botly.com.ar", gateway_api_key="global-token")
    monkeypatch.setattr(restricted, "get_settings", lambda: values)
    monkeypatch.setattr(auth_middleware, "get_settings", lambda: values)
    monkeypatch.setattr(auth_middleware, "authenticate_instance_token",
                        lambda token: {"instance": "evolution_instance"} if token == "prod-key" else None)
    return values


# --- the DEV key -----------------------------------------------------------------------------------

def _call(token: str, path: str, method: str = "POST"):
    request = Request({"type": "http", "method": method, "path": path, "query_string": b"",
                       "headers": [(b"authorization", f"Bearer {token}".encode())]})
    response = asyncio.run(AuthMiddleware(app=lambda *_: None).dispatch(
        request, lambda _request: Response(status_code=204)))
    return response.status_code, request


def test_the_dev_key_only_reaches_the_canonical_send():
    status, request = _call(DEV_KEY, "/v1/outbound/messages")
    assert status == 204 and request.state.auth_instance == "evolution_instance" and request.state.restricted
    for path, method in [("/v1/outbound/messages", "GET"), ("/messages/evolution_instance", "POST"),
                         ("/messages/evolution_instance/timeline", "GET"), ("/v2/outbound/messages", "POST"),
                         ("/v2/history/messages", "POST"), ("/v2/group-transport/automatic", "POST"),
                         ("/instances/evolution_instance/media/x", "GET"), ("/instances", "GET")]:
        assert _call(DEV_KEY, path, method)[0] == 403, path


def test_the_production_key_keeps_working_as_before():
    for path in ("/messages/evolution_instance", "/v1/outbound/messages", "/v2/outbound/messages"):
        status, request = _call("prod-key", path)
        assert status == 204 and not getattr(request.state, "restricted", False)


@pytest.mark.parametrize("name", ["restricted_key_sha256", "restricted_key_instance"])
def test_without_a_full_configuration_there_is_no_dev_key(settings, name):
    setattr(settings, name, "")
    assert restricted.instance_for_key(DEV_KEY) is None


# --- what it sends ---------------------------------------------------------------------------------

class _Registry:
    record = {"id": "c1", "legacy_name": "evolution_instance", "provider_id": "evolution",
              "channel_id": "whatsapp"}

    def connection_record(self, name: str):
        return self.record if name == "evolution_instance" else None

    def connection_records(self):
        return [self.record]


class _Reached(Exception):
    def __init__(self, claim):
        self.claim = claim


class _AttemptStore:
    def create_or_get_by_idempotency(self, **kwargs):
        raise _Reached(kwargs)  # everything before this allowed the send


def _deliver(*, dev: bool = True, recipient: str = ALLOWED, key: str = "core:1", registry=None,
             channel_id: str | None = None, **payload):
    message = CanonicalOutboundMessage.model_validate({
        "channel": {"id": channel_id or str(uuid4()), "type": "whatsapp", "provider": "evolution"},
        "recipient": {"externalId": recipient},
        "message": {"kind": "text", "content": "hola", "attachments": [], **payload},
        "idempotencyKey": key,
    })
    service = CanonicalOutboundService(registry=registry or _Registry(), connection_manager=SimpleNamespace(),
                                       attempt_store=_AttemptStore())
    return asyncio.run(service.deliver(message=message, authenticated_instance="evolution_instance",
                                       restricted=dev))


@pytest.mark.parametrize("recipient", [ALLOWED, ALLOWED + "@s.whatsapp.net"])
def test_the_dev_key_sends_text_to_an_allowed_number_apart_from_production(recipient):
    with pytest.raises(_Reached) as dev:
        _deliver(recipient=recipient)
    with pytest.raises(_Reached) as prod:
        _deliver(dev=False, recipient=recipient)
    assert prod.value.claim["idempotency_key"] == "core:1"
    assert dev.value.claim["idempotency_key"] == restricted.idempotency_scope("core:1") != "core:1"


@pytest.mark.parametrize("kwargs", [
    {"recipient": OTHER},
    {"kind": "image", "attachments": [{"kind": "image", "url": "http://127.0.0.1:8000/x"}]},
    {"attachments": [{"kind": "image", "url": "http://127.0.0.1:8000/x"}]},
    {"replyTo": {"providerMessageId": "m1", "chatExternalId": OTHER + "@s.whatsapp.net"}},
    {"kind": "location", "location": {"latitude": 0, "longitude": 0}},
])
def test_the_dev_key_cannot_send_anything_else_but_production_can(kwargs):
    with pytest.raises(CanonicalOutboundError) as error:
        _deliver(**kwargs)
    assert error.value.status_code == 403 and error.value.code.startswith("restricted_")
    if "recipient" in kwargs:
        with pytest.raises(_Reached):
            _deliver(dev=False, **kwargs)


class _BoundRegistry(_Registry):
    """The connection as production leaves it: bound to production's own Core channel."""
    channel_id = str(uuid4())
    record = {**_Registry.record, "core_channel": {"channelId": channel_id, "source": "core_sync"}}


def test_the_dev_key_sends_through_a_connection_bound_to_the_production_channel():
    with pytest.raises(_Reached) as dev:
        _deliver(registry=_BoundRegistry())
    assert dev.value.claim["instance"] == "evolution_instance"
    assert _BoundRegistry.record["core_channel"]["channelId"] == _BoundRegistry.channel_id


def test_any_other_key_still_needs_the_bound_channel():
    with pytest.raises(CanonicalOutboundError) as error:
        _deliver(dev=False, registry=_BoundRegistry())
    assert (error.value.status_code, error.value.code) == (409, "channel_connection_mismatch")
    with pytest.raises(_Reached):
        _deliver(dev=False, registry=_BoundRegistry(), channel_id=_BoundRegistry.channel_id)


@pytest.mark.parametrize("kwargs", [
    {"recipient": OTHER},
    {"kind": "image", "attachments": [{"kind": "image", "url": "http://127.0.0.1:8000/x"}]},
])
def test_a_bound_connection_does_not_widen_what_the_dev_key_sends(kwargs):
    with pytest.raises(CanonicalOutboundError) as error:
        _deliver(registry=_BoundRegistry(), **kwargs)
    assert error.value.status_code == 403 and error.value.code.startswith("restricted_")


def test_an_empty_recipient_list_allows_nobody(settings):
    settings.restricted_recipients = ""
    with pytest.raises(CanonicalOutboundError):
        _deliver()


# --- what the DEV webhook receives -----------------------------------------------------------------

def _inbound(sender: str, instance: str = "evolution_instance") -> dict:
    data = _message_data({"from": sender, "id": "wamid.1", "type": "text", "text": {"body": "hola"},
                          "timestamp": "1700000000"}, [])
    event = {"event": "MESSAGES_UPSERT", "instance": instance, "data": data,
             "metaCloud": {"entry": [{"changes": [{"value": {"messages": [{"from": OTHER, "text": "secreto"}]}}]}]}}
    return _to_bot_payload(process_incoming_webhook(event, "r1")["normalized"])


def _status(recipient: str) -> dict:
    event = {"event": "MESSAGES_UPDATE", "instance": "evolution_instance", "provider": "meta",
             "data": {"key": {"id": "wamid.3", "remoteJid": recipient, "fromMe": True}, "status": "delivered"},
             "metaCloud": {"entry": [OTHER]}}
    return _to_bot_payload(process_incoming_webhook(event, "r2")["normalized"])


def test_only_the_test_number_reaches_dev_and_without_the_providers_batch():
    for payload in (_inbound(ALLOWED), _status(ALLOWED)):
        forwarded = restricted.payload_for_restricted_webhook(payload)
        assert forwarded is not None
        text = json.dumps(forwarded, default=str)
        assert OTHER not in text and "secreto" not in text and "metaCloud" not in text
    assert restricted.payload_for_restricted_webhook(_inbound(ALLOWED))["text"] == "hola"
    assert restricted.payload_for_restricted_webhook(_inbound(OTHER)) is None
    assert restricted.payload_for_restricted_webhook(_status(OTHER)) is None
    assert restricted.payload_for_restricted_webhook(_inbound(ALLOWED, instance="another")) is None
    group = _inbound(ALLOWED)
    group["context"]["chat"]["isGroup"] = True
    assert restricted.payload_for_restricted_webhook(group) is None
    assert restricted.payload_for_restricted_webhook({"instance": "evolution_instance", "event": "other"}) is None


@pytest.mark.parametrize("url", ["https://dev.botly.com.ar/api/v1/webhook/inbound",
                                 "https://DEV.botly.com.ar./x?y=1", "http://dev.botly.com.ar:8443/x"])
def test_every_url_on_the_dev_host_is_filtered_before_anything_is_stored(monkeypatch, url):
    assert restricted.is_restricted_webhook(url)
    for name in ("append_dispatch_history",):
        monkeypatch.setattr(webhook_delivery, name, lambda *a, **k: pytest.fail("stored"))
    monkeypatch.setattr(webhook_delivery.httpx, "AsyncClient", lambda *a, **k: pytest.fail("sent"))
    result = asyncio.run(webhook_delivery.dispatch_webhook_with_retry(
        payload=_inbound(OTHER), request_id="r", item={"id": "w", "url": url}))
    assert result["ok"] and result["status"] == "filtered"


def test_the_production_webhook_is_not_filtered():
    assert not restricted.is_restricted_webhook("http://botly-api:8000/api/v1/webhook/inbound")
    assert not restricted.is_restricted_webhook("https://api.botly.com.ar/api/v1/webhook/inbound")
    assert not restricted.is_restricted_webhook("http://[x")  # malformed: no exception


def test_without_any_setting_the_dev_host_receives_nothing(settings):
    for name in ("restricted_key_sha256", "restricted_key_instance", "restricted_recipients",
                 "restricted_webhook_hosts"):
        setattr(settings, name, "")
    assert restricted.is_restricted_webhook("https://dev.botly.com.ar/api/v1/webhook/inbound")
    assert restricted.payload_for_restricted_webhook(_inbound(ALLOWED)) is None


def test_the_dev_webhook_is_never_the_one_production_manages():
    from app.services.restricted_instances import own_hooks as _own_hooks

    dev = {"id": "d", "url": "https://dev.botly.com.ar/api/v1/webhook/inbound"}
    prod = {"id": "p", "url": "http://botly-api:8000/api/v1/webhook/inbound"}
    assert _own_hooks([dev, prod]) == [prod]


def test_account_groups_of_production_ignore_the_dev_webhook(monkeypatch):
    import app.services.group_transport as group_transport
    import app.services.instance_webhooks as instance_webhooks
    from app.models.canonical_v2 import GroupPolicy

    prod = {"id": "p", "enabled": True, "url": "http://botly-api:8000/api/v1/webhook/inbound"}
    dev = {"id": "d", "enabled": True, "url": "https://dev.botly.com.ar/api/v1/webhook/inbound"}
    monkeypatch.setattr(instance_webhooks, "list_instance_webhooks", lambda *a, **k: [dev, prod])
    parsed = SimpleNamespace(enabled=True, admission="account", excludedGroups=[], authorizedGroups=[],
                             connectionRef="c1", coreChannelId="core", bindingId="b1")
    monkeypatch.setattr(GroupPolicy, "model_validate", classmethod(lambda cls, value: parsed))
    monkeypatch.setattr(group_transport, "get_settings", lambda: SimpleNamespace(enable_group_messages=True))
    record = {"id": "c1", "legacy_name": "evolution_instance", "provider_id": "evolution", "channel_id": "whatsapp",
              "core_channel": {"channelId": "core", "bindingId": "b1", "inboundUrl": prod["url"], "groupTransport": {}}}
    assert group_transport.require_policy(record) is parsed


# --- startup ---------------------------------------------------------------------------------------

def test_startup_says_what_is_open_or_half_configured(monkeypatch, settings):
    seen = []
    monkeypatch.setattr(restricted, "logger", SimpleNamespace(
        warning=lambda event, **kw: seen.append(event), error=lambda event, **kw: seen.append(event)))
    restricted.report()
    settings.restricted_recipients = ""
    restricted.report()
    for name in ("restricted_key_sha256", "restricted_key_instance"):
        setattr(settings, name, "")
    restricted.report()
    assert seen == ["restricted_access_active", "restricted_access_incomplete"]
