from __future__ import annotations

import hashlib
import hmac
import json
import time
from unittest.mock import AsyncMock
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.main import app
from app.routers import meta_webhook, webhooks
from app.services import credential_manager
from app.services.instagram_webhook import InstagramWebhookError


def _settings(
    *,
    verify_token: str = "verify-token",
    app_secret: str = "app-secret",
    instagram_app_secret: str = "instagram-app-secret",
) -> SimpleNamespace:
    return SimpleNamespace(
        meta_webhook_verify_token=verify_token,
        meta_webhook_require_signature=True,
        meta_app_secret=app_secret,
        instagram_app_secret=instagram_app_secret,
        bot_webhook_max_queue=200,
    )


def _signature(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def test_shared_meta_webhook_requires_the_secret_for_its_object(monkeypatch) -> None:
    settings = _settings()
    monkeypatch.setattr(meta_webhook, "get_settings", lambda: settings)
    monkeypatch.setattr(meta_webhook, "process_instagram_webhook", lambda *_args, **_kwargs: ())
    client = TestClient(app)

    cases = [
        ("instagram", settings.instagram_app_secret),
        ("whatsapp_business_account", settings.meta_app_secret),
    ]
    for webhook_object, matching_secret in cases:
        body = json.dumps({"object": webhook_object, "entry": []}, separators=(",", ":")).encode("utf-8")
        other_secret = settings.meta_app_secret if webhook_object == "instagram" else settings.instagram_app_secret

        assert client.post("/webhooks/meta", content=body, headers={"X-Hub-Signature-256": _signature(body, matching_secret)}).status_code == 200
        assert client.post("/webhooks/meta", content=body, headers={"X-Hub-Signature-256": _signature(body, other_secret)}).status_code == 401
        assert client.post("/webhooks/meta", content=body, headers={"X-Hub-Signature-256": "sha256=invalid"}).status_code == 401
        assert client.post("/webhooks/meta", content=body).status_code == 401


def test_instagram_resolution_rejection_logs_only_safe_lookup_context(monkeypatch) -> None:
    class _Logger:
        def __init__(self):
            self.warnings = []

        def info(self, *_args, **_kwargs):
            pass

        def warning(self, _event, **fields):
            self.warnings.append(fields)

    logger = _Logger()
    settings = _settings()
    body = json.dumps({"object": "instagram", "entry": [{"id": "222222", "messaging": []}]}, separators=(",", ":")).encode()
    monkeypatch.setattr(meta_webhook, "get_settings", lambda: settings)
    monkeypatch.setattr(meta_webhook, "logger", logger)
    monkeypatch.setattr(
        meta_webhook,
        "process_instagram_webhook",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            InstagramWebhookError(
                "Instagram connection cannot receive webhooks",
                status_code=404,
                provider_account_id="222222",
                connection_lookup_result="not_found",
            )
        ),
    )

    response = TestClient(app).post("/webhooks/meta", content=body, headers={"X-Hub-Signature-256": _signature(body, settings.instagram_app_secret)})

    assert response.status_code == 404
    rejection = next(item for item in logger.warnings if item.get("connection_lookup_result") == "not_found")
    assert rejection["provider"] == "meta"
    assert rejection["channel_type"] == "instagram"
    assert rejection["provider_account_id"] == "222222"
    assert rejection["request_id"]


def test_instagram_messages_use_the_connection_webhook_dispatch(monkeypatch) -> None:
    settings = _settings()
    body = json.dumps({"object": "instagram", "entry": [{"id": "ig-account", "messaging": [{}]}]}, separators=(",", ":")).encode()
    canonical = {
        "eventId": "ig-event-1", "eventType": "message.created", "occurredAt": "2026-09-24T12:00:00Z",
        "transport": {"provider": "meta", "channelType": "instagram", "connectionRef": "connection-1", "providerAccountRef": "ig-account"},
        "message": {"providerMessageId": "mid-1", "direction": "inbound", "kind": "text", "content": "hola", "sender": {"externalId": "sender-1"}, "recipient": {"externalId": "ig-account"}, "attachments": []},
        "metadata": {}, "trace": {"requestId": "request-1", "correlationId": "correlation-1"}, "raw": None,
    }
    forward = AsyncMock()
    monkeypatch.setattr(meta_webhook, "get_settings", lambda: settings)
    monkeypatch.setattr(meta_webhook, "process_instagram_webhook", lambda *_args, **_kwargs: (canonical,))
    monkeypatch.setattr(meta_webhook, "get_connection_service", lambda: SimpleNamespace(connection_runtime_name=lambda _id: "setup_runtime_1"))
    monkeypatch.setattr(meta_webhook, "_forward_to_instance_webhooks", forward)

    response = TestClient(app).post("/webhooks/meta", content=body, headers={"X-Hub-Signature-256": _signature(body, settings.instagram_app_secret)})

    assert response.status_code == 200
    assert forward.await_count == 1
    assert forward.await_args.args[0] == canonical
    assert forward.await_args.kwargs == {"instance_name_override": "setup_runtime_1"}


def test_canonical_delivery_always_declares_its_contract() -> None:
    item = {
        "id": "hook-1",
        "customHeaders": {"X-Existing": "kept", "x-botly-contract-version": "legacy-v1"},
    }
    payload = {
        "eventId": "event-1",
        "eventType": "message.created",
        "transport": {"provider": "meta", "channelType": "instagram"},
        "message": {"kind": "text"},
    }

    prepared = webhooks._webhook_item_for_payload(item, payload)

    assert prepared["customHeaders"] == {
        "X-Existing": "kept",
        "X-Botly-Contract-Version": "canonical-v1",
    }
    assert item["customHeaders"]["x-botly-contract-version"] == "legacy-v1"
    assert webhooks._webhook_payload_for_dispatch(payload, "dispatch-1") == payload


def test_legacy_delivery_keeps_dispatch_id_in_body() -> None:
    payload = {"type": "message", "message": {"id": "message-1"}}

    assert webhooks._webhook_payload_for_dispatch(payload, "dispatch-1") == {
        **payload,
        "dispatchId": "dispatch-1",
    }


def test_meta_webhook_returns_the_exact_challenge(monkeypatch) -> None:
    monkeypatch.setattr(meta_webhook, "get_settings", lambda: _settings())
    client = TestClient(app)

    response = client.get(
        "/webhooks/meta",
        params={"hub.mode": "subscribe", "hub.verify_token": "verify-token", "hub.challenge": "123456"},
    )

    assert response.status_code == 200
    assert response.text == "123456"
    assert response.headers["content-type"].startswith("text/plain")
    assert client.get("/webhooks/meta", params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "123456"}).status_code == 403


def test_meta_webhook_accepts_signed_message_status_and_error(monkeypatch, tmp_path) -> None:
    settings = _settings()
    store_path = tmp_path / "credentials.json"
    monkeypatch.setattr(meta_webhook, "get_settings", lambda: settings)
    # This contract test verifies the synchronous Meta acknowledgement.  A
    # configured local webhook target must not turn it into a real network
    # delivery or make its result depend on developer-machine state.
    monkeypatch.setattr(meta_webhook, "_forward_to_instance_webhooks", AsyncMock())
    monkeypatch.setattr(meta_webhook, "_process_cloud_event", AsyncMock(return_value="queued"))
    monkeypatch.setattr(
        credential_manager,
        "get_settings",
        lambda: SimpleNamespace(
            official_credentials_path=str(store_path),
            official_credentials_encryption_key="test-encryption-key",
        ),
    )
    credential_manager.get_credential_manager().upsert_official_credentials(
        instance_name="cloud_test",
        access_token="access-token",
        phone_number_id="phone_123",
        business_account_id="waba_123",
        source="test",
    )
    now = str(int(time.time()))
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"field": "messages", "value": {
            "metadata": {"phone_number_id": "phone_123"},
            "messages": [{"from": "5491100000000", "id": "wamid.message", "timestamp": now, "type": "text", "text": {"body": "hola"}}],
            "statuses": [{"id": "wamid.status", "recipient_id": "5491100000000", "timestamp": now, "status": "delivered"}],
            "errors": [{"code": 131000}],
        }}]}],
    }
    body = json.dumps(payload).encode("utf-8")
    signature = "sha256=" + hmac.new(b"app-secret", body, hashlib.sha256).hexdigest()

    response = TestClient(app).post("/webhooks/meta", content=body, headers={"X-Hub-Signature-256": signature})

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "messages": 1, "statuses": 1, "changes": 1, "errors": 1, "unmapped": 0, "echoes": 0, "history": 0, "templates": 0}
    assert TestClient(app).post("/webhooks/meta", content=body, headers={"X-Hub-Signature-256": "sha256=bad"}).status_code == 401


def test_meta_webhook_forwards_app_echoes_and_stores_coexistence_history(monkeypatch, tmp_path) -> None:
    from app.services import cloud_coexistence

    settings = _settings()
    monkeypatch.setattr(meta_webhook, "get_settings", lambda: settings)
    processed = AsyncMock(return_value="queued")
    monkeypatch.setattr(meta_webhook, "_process_cloud_event", processed)
    monkeypatch.setattr(credential_manager, "get_settings", lambda: SimpleNamespace(
        official_credentials_path=str(tmp_path / "credentials.json"), official_credentials_encryption_key="test-encryption-key"))
    credential_manager.get_credential_manager().upsert_official_credentials(
        instance_name="cloud_test", access_token="access-token", phone_number_id="phone_123", business_account_id="waba_123", source="test")
    chunks = []
    monkeypatch.setattr(cloud_coexistence, "record_history_chunk", lambda instance, item, number: chunks.append((instance, number)) or 2)
    payload = {"object": "whatsapp_business_account", "entry": [{"changes": [
        {"field": "smb_message_echoes", "value": {"metadata": {"phone_number_id": "phone_123", "display_phone_number": "+54 9 11 0000-0000"},
         "message_echoes": [{"from": "5491100000000", "to": "5491122223333", "id": "wamid.echo", "timestamp": "1", "type": "text", "text": {"body": "ok"}}]}},
        {"field": "history", "value": {"metadata": {"phone_number_id": "phone_123", "display_phone_number": "+54 9 11 0000-0000"},
         "history": [{"metadata": {"phase": 0, "chunk_order": 1, "progress": 10}, "threads": []}]}},
    ]}]}
    body = json.dumps(payload).encode("utf-8")
    signature = "sha256=" + hmac.new(b"app-secret", body, hashlib.sha256).hexdigest()
    response = TestClient(app).post("/webhooks/meta", content=body, headers={"X-Hub-Signature-256": signature})
    assert response.status_code == 200 and response.json()["echoes"] == 1 and response.json()["history"] == 2
    event = processed.await_args.kwargs["event"]
    assert event["data"]["key"] == {"id": "wamid.echo", "remoteJid": "5491122223333@s.whatsapp.net", "fromMe": True}
    assert chunks == [("cloud_test", "5491100000000")]


def _cloud_normalized(message: dict) -> dict:
    from app.services.normalization import normalize_webhook

    data = meta_webhook._message_data({"from": "5493511111111", "timestamp": "1", **message}, [])
    return normalize_webhook({"event": "MESSAGES_UPSERT", "instance": "cloud_test", "data": data})


def test_cloud_contact_cards_keep_name_phone_and_company() -> None:
    normalized = _cloud_normalized({"id": "wamid.C", "type": "contacts", "contacts": [
        {"name": {"formatted_name": "Ana Perez"}, "phones": [{"phone": "+54 9 351 222 3333", "wa_id": "5493512223333"}], "org": {"company": "Acme"}},
        {"name": {"first_name": "Luis", "last_name": "Gomez"}, "phones": [{"phone": "+54 11 4444 5555"}]},
    ]})

    assert normalized["subtype"] == "contact"
    cards = [{k: card[k] for k in ("name", "phone", "organization")} for card in normalized["content"]["contacts"]]
    assert cards == [
        {"name": "Ana Perez", "phone": "+54 9 351 222 3333", "organization": "Acme"},
        {"name": "Luis Gomez", "phone": "+54 11 4444 5555", "organization": None},
    ]


def test_cloud_contact_values_cannot_inject_vcard_lines() -> None:
    normalized = _cloud_normalized({"id": "wamid.C", "type": "contacts", "contacts": [
        {"name": {"formatted_name": "Ana\nTEL:+1 999"}, "phones": [{"phone": "+54 9 351\r\nORG:Evil"}]},
    ]})

    card = normalized["content"]["contacts"][0]
    assert card["phone"] == "+54 9 351 ORG:Evil" and card["organization"] is None
    fields = [line.split(":", 1)[0] for line in card["vcard"].splitlines()]
    assert fields == ["BEGIN", "VERSION", "FN", "TEL", "END"]
    assert card["name"] == "Ana TEL:+1 999"


def test_cloud_reaction_keeps_emoji_and_target_message() -> None:
    normalized = _cloud_normalized({"id": "wamid.R", "type": "reaction", "reaction": {"message_id": "wamid.TARGET", "emoji": "\u2764\ufe0f"}})

    assert normalized["subtype"] == "reaction"
    assert normalized["content"] == {"emoji": "\u2764\ufe0f"}
    assert normalized["context"]["targetMessage"]["messageId"] == "wamid.TARGET"
    assert normalized["metadata"]["removeReaction"] is False


def test_cloud_reaction_without_emoji_removes_it() -> None:
    normalized = _cloud_normalized({"id": "wamid.R2", "type": "reaction", "reaction": {"message_id": "wamid.TARGET"}})

    assert normalized["content"] == {"emoji": None}
    assert normalized["metadata"]["removeReaction"] is True
