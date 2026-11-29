"""Reactions, replies, locations, contacts and stickers over Evolution and WhatsApp Cloud."""
from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from app.adapters.evolution.adapter import EvolutionAdapter
from app.adapters.evolution.client import EvolutionClient
from app.adapters.evolution.errors import EvolutionError
from app.models.canonical_outbound import CanonicalOutboundMessage
from app.models.canonical_v2 import CanonicalOutboundV2
from app.providers.registry import ProviderRegistry
from app.services.canonical_outbound import (
    CanonicalOutboundError,
    CanonicalOutboundService,
)
from app.services.outbound_provider_attempts import OutboundProviderAttemptStore
from tests.test_group_transport_v2 import (  # noqa: F401  (pytest fixture)
    harness,
    outbound_body,
)


class _Registry:
    def __init__(self, provider: str) -> None:
        self.record = {"id": "conn-1", "legacy_name": "runtime", "provider_id": provider, "channel_id": "whatsapp", "core_channel": {}}

    def connection_record(self, name: str):
        return self.record if name == "runtime" else None

    def connection_records(self):
        return [self.record]


class _EvolutionManager:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def send_text(self, instance, number, text, *, quoted=None):
        self.calls.append(("sendText", number, text, quoted))
        return {"key": {"id": "evo-1"}}

    async def send_media(self, *args):
        self.calls.append(("send_media", *args))
        return {"key": {"id": "evo-2"}}

    async def send_message(self, instance, operation, payload):
        self.calls.append((operation, payload))
        return {"key": {"id": "evo-3"}}


class _Official:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def send_text(self, **kwargs):
        self.calls.append(("text", kwargs))
        return {"messageId": "wamid.1"}

    async def send_media(self, **kwargs):
        self.calls.append(("media", kwargs))
        return {"messageId": "wamid.2"}

    async def send_structured(self, **kwargs):
        self.calls.append(("structured", kwargs))
        return {"messageId": "wamid.3"}


def _message(payload: dict, *, recipient: str = "5493516509296") -> CanonicalOutboundMessage:
    return CanonicalOutboundMessage.model_validate({
        "channel": {"id": str(uuid4()), "type": "whatsapp", "provider": "evolution"},
        "recipient": {"externalId": recipient},
        "message": payload,
        "idempotencyKey": f"core:test:{uuid4()}",
        "metadata": {"origin": "advisor"},
    })


def _deliver(tmp_path, provider: str, message, manager=None):
    service = CanonicalOutboundService(
        registry=_Registry(provider), connection_manager=manager or _EvolutionManager(), connection_service=object(),
        provider_registry=ProviderRegistry(), attempt_store=OutboundProviderAttemptStore(tmp_path / "attempts.json"),
    )
    return asyncio.run(service.deliver(message=message, authenticated_instance="runtime"))


@pytest.fixture
def official(monkeypatch):
    provider = _Official()
    import app.providers.whatsapp_official as official_module
    monkeypatch.setattr(official_module, "get_official_whatsapp_provider", lambda: provider)
    return provider


STICKER = [{"kind": "sticker", "url": "https://core.example/files/s?token=t", "mimeType": "image/webp", "filename": "s.webp"}]
REF = {"providerMessageId": "ABC123", "fromMe": False, "chatExternalId": "123456789@lid", "text": "¿Tienen turno?"}


# --- Evolution -------------------------------------------------------------

def test_evolution_reaction_targets_the_message_in_the_contact_chat(tmp_path):
    manager = _EvolutionManager()
    result = _deliver(tmp_path, "evolution", _message({"kind": "reaction", "reaction": {"target": REF, "emoji": "👍"}}), manager)

    assert result["providerMessageId"] == "evo-3"
    assert manager.calls == [("sendReaction", {"key": {"remoteJid": "123456789@lid", "fromMe": False, "id": "ABC123"}, "reaction": "👍"})]


def test_evolution_direct_reference_cannot_point_at_a_group(tmp_path):
    manager = _EvolutionManager()
    target = {**REF, "chatExternalId": "120363000000000000@g.us"}
    _deliver(tmp_path, "evolution", _message({"kind": "reaction", "reaction": {"target": target, "emoji": ""}}), manager)

    assert manager.calls[0][1]["key"]["remoteJid"] == "5493516509296@s.whatsapp.net"


def test_evolution_text_reply_quotes_the_message(tmp_path):
    manager = _EvolutionManager()
    _deliver(tmp_path, "evolution", _message({"kind": "text", "content": "Sí, mañana", "replyTo": REF}), manager)

    assert manager.calls == [("sendText", "5493516509296", "Sí, mañana", {
        "key": {"remoteJid": "123456789@lid", "id": "ABC123", "fromMe": False},
        "message": {"conversation": "¿Tienen turno?"},
    })]


def test_evolution_location_contact_and_sticker(tmp_path):
    manager = _EvolutionManager()
    _deliver(tmp_path, "evolution", _message({"kind": "location", "location": {"latitude": -31.4, "longitude": -64.18, "name": "Local"}}), manager)
    _deliver(tmp_path, "evolution", _message({"kind": "contact", "contacts": [{"name": "Ana", "phone": "+54 9 351 111-2222", "organization": "Lavadero"}]}), manager)
    _deliver(tmp_path, "evolution", _message({"kind": "sticker", "attachments": STICKER}), manager)

    assert manager.calls[0] == ("sendLocation", {"number": "5493516509296", "latitude": -31.4, "longitude": -64.18, "name": "Local", "address": ""})
    assert manager.calls[1] == ("sendContact", {"number": "5493516509296", "contact": [
        {"fullName": "Ana", "wuid": "5493511112222", "phoneNumber": "+54 9 351 111-2222", "organization": "Lavadero"}]})
    assert manager.calls[2] == ("sendSticker", {"number": "5493516509296", "sticker": STICKER[0]["url"]})


def test_evolution_media_reply_goes_through_send_media_with_quote(tmp_path):
    manager = _EvolutionManager()
    image = [{"kind": "image", "url": "https://core.example/files/i", "mimeType": "image/jpeg", "filename": "foto.jpg"}]
    _deliver(tmp_path, "evolution", _message({"kind": "image", "content": "Mirá", "attachments": image, "replyTo": REF}), manager)

    operation, body = manager.calls[0]
    assert operation == "sendMedia"
    assert body["quoted"]["key"]["id"] == "ABC123"
    assert (body["mediatype"], body["caption"], body["media"]) == ("image", "Mirá", image[0]["url"])


def test_evolution_adapter_refuses_operations_outside_the_allow_list():
    adapter = EvolutionAdapter(EvolutionClient())
    with pytest.raises(EvolutionError):
        asyncio.run(adapter.send_message("runtime", "deleteMessage", {}))


def test_adapter_posts_reaction_to_evolution_endpoint():
    seen = []

    def receive(request):
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"key": {"id": "evo-r"}})

    async def run():
        client = EvolutionClient()
        client._client = httpx.AsyncClient(base_url="https://evolution.invalid", transport=httpx.MockTransport(receive))
        await EvolutionAdapter(client).send_message("runtime", "sendReaction", {"key": {"id": "X"}, "reaction": "❤️"})
        await client.close()

    asyncio.run(run())
    assert seen == [("/message/sendReaction/runtime", {"key": {"id": "X"}, "reaction": "❤️"})]


# --- WhatsApp Cloud --------------------------------------------------------

def test_cloud_reaction_location_contacts_and_reply(tmp_path, official):
    _deliver(tmp_path, "meta", _message({"kind": "reaction", "reaction": {"target": REF, "emoji": "🙏"}}))
    _deliver(tmp_path, "meta", _message({"kind": "location", "location": {"latitude": 1.5, "longitude": 2.5, "address": "Calle 1"}}))
    _deliver(tmp_path, "meta", _message({"kind": "contact", "contacts": [{"name": "Ana", "phone": "+5493511112222"}]}))
    _deliver(tmp_path, "meta", _message({"kind": "text", "content": "Dale", "replyTo": REF}))

    assert official.calls[0] == ("structured", {"instance_name": "runtime", "number": "5493516509296", "message_type": "reaction",
                                                "body": {"message_id": "ABC123", "emoji": "🙏"}})
    assert official.calls[1][1]["body"] == {"latitude": 1.5, "longitude": 2.5, "address": "Calle 1"}
    assert official.calls[2][1]["body"] == [{"name": {"formatted_name": "Ana", "first_name": "Ana"},
                                             "phones": [{"phone": "+5493511112222", "wa_id": "5493511112222", "type": "CELL"}]}]
    assert official.calls[3] == ("text", {"instance_name": "runtime", "number": "5493516509296", "text": "Dale", "context_message_id": "ABC123"})


def test_cloud_sticker_is_uploaded_as_sticker(tmp_path, official, monkeypatch):
    async def fake_get(self, url, **kwargs):
        return httpx.Response(200, content=b"RIFF0000WEBP", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    _deliver(tmp_path, "meta", _message({"kind": "sticker", "attachments": STICKER}))

    assert official.calls[0][0] == "media"
    assert (official.calls[0][1]["media_type"], official.calls[0][1]["mime_type"]) == ("sticker", "image/webp")


# --- Contract --------------------------------------------------------------

@pytest.mark.parametrize("payload", [
    {"kind": "reaction"},
    {"kind": "text", "content": "x", "reaction": {"target": REF, "emoji": "👍"}},
    {"kind": "location"},
    {"kind": "contact", "contacts": []},
    {"kind": "contact", "contacts": [{"name": "Ana", "phone": "llamame"}]},
    {"kind": "location", "location": {"latitude": 95, "longitude": 0}},
    {"kind": "reaction", "reaction": {"target": REF, "emoji": "👍"}, "replyTo": REF},
])
def test_contract_rejects_incomplete_or_mixed_payloads(payload):
    with pytest.raises(ValidationError):
        _message(payload)


def test_structured_kinds_carry_no_attachment(tmp_path):
    message = _message({"kind": "location", "location": {"latitude": 0, "longitude": 0}, "attachments": STICKER})
    with pytest.raises(CanonicalOutboundError):
        _deliver(tmp_path, "evolution", message)


# --- Groups ----------------------------------------------------------------

def _group(policy, **changes):
    body = outbound_body(policy)
    body.update(changes)
    return CanonicalOutboundV2.model_validate(body)


def test_advisor_writes_in_a_group_without_quoting(harness, tmp_path):  # noqa: F811
    registry, _record, policy, *_ = harness
    manager = _EvolutionManager()
    service = CanonicalOutboundService(registry=registry, connection_manager=manager,
                                       attempt_store=OutboundProviderAttemptStore(tmp_path / "attempts.json"))
    message = _group(policy, replyTo=None, metadata={"origin": "advisor"},
                     message={"kind": "reaction", "reaction": {"target": {**REF, "participant": "author-a@lid"}, "emoji": "👍"}})

    asyncio.run(service.deliver(message=message, authenticated_instance="synthetic-instance"))

    assert manager.calls == [("sendReaction", {"key": {"remoteJid": "synthetic-team@g.us", "fromMe": False, "id": "ABC123",
                                                       "participant": "author-a@lid"}, "reaction": "👍"})]


def test_bot_still_needs_a_quote_and_text_in_groups(harness, tmp_path):  # noqa: F811
    registry, _record, policy, *_ = harness
    service = CanonicalOutboundService(registry=registry, connection_manager=_EvolutionManager(),
                                       attempt_store=OutboundProviderAttemptStore(tmp_path / "attempts.json"))
    with pytest.raises(CanonicalOutboundError) as missing_quote:
        asyncio.run(service.deliver(message=_group(policy, replyTo=None), authenticated_instance="synthetic-instance"))
    assert missing_quote.value.code == "group_quote_required"
    location = {"kind": "location", "location": {"latitude": 0, "longitude": 0}}
    with pytest.raises(CanonicalOutboundError) as not_text:
        asyncio.run(service.deliver(message=_group(policy, message=location), authenticated_instance="synthetic-instance"))
    assert not_text.value.code == "message_kind_unsupported"


def test_advisor_cannot_write_in_an_unauthorized_group(harness, tmp_path):  # noqa: F811
    registry, _record, policy, *_ = harness
    service = CanonicalOutboundService(registry=registry, connection_manager=_EvolutionManager(),
                                       attempt_store=OutboundProviderAttemptStore(tmp_path / "attempts.json"))
    message = _group(policy, replyTo=None, metadata={"origin": "advisor"},
                     recipient={"type": "group", "externalId": "someone-else@g.us"})
    with pytest.raises(CanonicalOutboundError) as denied:
        asyncio.run(service.deliver(message=message, authenticated_instance="synthetic-instance"))
    assert denied.value.code == "group_not_authorized"


def test_advisor_cannot_send_files_to_a_group(harness, tmp_path):  # noqa: F811
    registry, _record, policy, *_ = harness
    manager = _EvolutionManager()
    service = CanonicalOutboundService(registry=registry, connection_manager=manager,
                                       attempt_store=OutboundProviderAttemptStore(tmp_path / "attempts.json"))
    image = [{"kind": "image", "url": "https://core.example/files/i?token=t", "mimeType": "image/jpeg", "filename": "i.jpg"}]
    for payload in ({"kind": "image", "attachments": image}, {"kind": "sticker", "attachments": STICKER}):
        message = _group(policy, replyTo=None, metadata={"origin": "advisor"}, message=payload)
        with pytest.raises(CanonicalOutboundError) as denied:
            asyncio.run(service.deliver(message=message, authenticated_instance="synthetic-instance"))
        assert denied.value.code == "message_kind_unsupported"
    assert manager.calls == []
