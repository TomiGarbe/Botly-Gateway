"""The DEV exception: a restricted instance only sends plain text to its allowed numbers."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.requests import Request
from starlette.responses import Response

import app.middleware.auth as auth_middleware
import app.services.restricted_instances as restricted
from app.middleware.auth import AuthMiddleware
from app.models.canonical_outbound import CanonicalOutboundMessage
from app.services.canonical_outbound import CanonicalOutboundError, CanonicalOutboundService

ALLOWED = "5491100000000"


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    values = SimpleNamespace(restricted_instances="evolution_instance", restricted_instance_recipients=ALLOWED,
                             gateway_api_key="global-token")
    monkeypatch.setattr(restricted, "get_settings", lambda: values)
    monkeypatch.setattr(auth_middleware, "get_settings", lambda: values)
    return values


def _message(channel_id: str, *, recipient: str = ALLOWED, **payload) -> CanonicalOutboundMessage:
    return CanonicalOutboundMessage.model_validate({
        "channel": {"id": channel_id, "type": "whatsapp", "provider": "evolution"},
        "recipient": {"externalId": recipient},
        "message": {"kind": "text", "content": "hola", "attachments": [], **payload},
        "idempotencyKey": "core:test:restricted",
    })


class _Registry:
    def __init__(self, channel_id: str) -> None:
        self.record = {"id": "c1", "legacy_name": "evolution_instance", "provider_id": "evolution",
                       "channel_id": "whatsapp", "core_channel": {"channelId": channel_id}}

    def connection_record(self, name: str):
        return self.record if name == "evolution_instance" else None

    def connection_records(self):
        return [self.record]


class _Reached(Exception):
    pass


class _AttemptStore:
    def create_or_get_by_idempotency(self, **kwargs):
        raise _Reached()  # everything before this allowed the send


def _deliver(authenticated: str | None = "evolution_instance", **kwargs):
    channel = str(uuid4())
    service = CanonicalOutboundService(registry=_Registry(channel), connection_manager=SimpleNamespace(),
                                       attempt_store=_AttemptStore())
    return asyncio.run(service.deliver(message=_message(channel, **kwargs), authenticated_instance=authenticated))


@pytest.mark.parametrize("authenticated", ["evolution_instance", None])
@pytest.mark.parametrize("recipient", [ALLOWED, ALLOWED + "@s.whatsapp.net"])
def test_text_to_an_allowed_number_goes_on(authenticated, recipient):
    with pytest.raises(_Reached):
        _deliver(authenticated, recipient=recipient)


@pytest.mark.parametrize("authenticated", ["evolution_instance", None])
@pytest.mark.parametrize("kwargs", [
    {"recipient": "5491199999999"},
    {"kind": "image", "attachments": [{"kind": "image", "url": "http://127.0.0.1:8000/x"}]},
    {"attachments": [{"kind": "image", "url": "http://127.0.0.1:8000/x"}]},
    {"replyTo": {"providerMessageId": "m1", "chatExternalId": "5491199999999@s.whatsapp.net"}},
    {"kind": "location", "location": {"latitude": 0, "longitude": 0}},
])
def test_anything_else_is_refused_before_it_is_stored_or_sent(authenticated, kwargs):
    with pytest.raises(CanonicalOutboundError) as error:
        _deliver(authenticated, **kwargs)
    assert error.value.status_code == 403 and error.value.code.startswith("restricted_")


def test_an_empty_recipient_list_allows_nobody(settings):
    settings.restricted_instance_recipients = ""
    with pytest.raises(CanonicalOutboundError) as error:
        _deliver()
    assert error.value.code == "restricted_recipient"


def test_other_instances_are_not_affected(settings):
    settings.restricted_instances = "another_instance"
    with pytest.raises(_Reached):
        _deliver(recipient="5491199999999")


def test_startup_says_when_a_name_restricts_nothing(monkeypatch, settings):
    seen = []
    monkeypatch.setattr(restricted, "logger", SimpleNamespace(
        warning=lambda event, **kw: seen.append((event, kw["instance"])),
        error=lambda event, **kw: seen.append((event, kw["instance"]))))
    monkeypatch.setattr(restricted, "get_instance_key_info",
                        lambda name: {"hasApiKey": name == "evolution_instance"})
    settings.restricted_instances = "evolution_instance,typo"
    restricted.report()
    assert seen == [("restricted_instance_active", "evolution_instance"),
                    ("restricted_instance_unknown_name", "typo")]


def _call(path: str, method: str = "POST") -> int:
    request = Request({"type": "http", "method": method, "path": path,
                       "headers": [(b"authorization", b"Bearer instance-token")]})
    return asyncio.run(AuthMiddleware(app=lambda *_: None).dispatch(
        request, lambda _request: Response(status_code=204))).status_code


def test_the_instance_key_only_reaches_the_canonical_send(monkeypatch):
    monkeypatch.setattr(auth_middleware, "authenticate_instance_token",
                        lambda token: {"instance": "evolution_instance"} if token == "instance-token" else None)
    assert _call("/v1/outbound/messages") == 204
    for path, method in [("/v1/outbound/messages", "GET"), ("/messages/evolution_instance", "POST"),
                         ("/messages/evolution_instance/timeline", "GET"), ("/v2/outbound/messages", "POST"),
                         ("/v2/history/messages", "POST"), ("/v2/group-transport/automatic", "POST"),
                         ("/instances/evolution_instance/media/x", "GET")]:
        assert _call(path, method) == 403, path
