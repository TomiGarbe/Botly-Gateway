"""An instance name reaches the Gateway only as plain [a-z0-9_]+, and one Core channel
cannot take over or turn off the webhook another channel has on an instance."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app.middleware.auth as auth_middleware
from app.main import api
from app.routers import instance_webhooks as router

KEY = "test-only-gateway-key"
CHANNEL_A = "11111111-1111-1111-1111-111111111111"
CHANNEL_B = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(auth_middleware, "get_settings", lambda: SimpleNamespace(gateway_api_key=KEY))
    return TestClient(api, headers={"X-API-Key": KEY})


@pytest.fixture
def store(monkeypatch):
    """In-memory webhooks, so the routes run without the state file."""
    hooks: dict[str, list[dict]] = {}

    def create(instance, **kw):
        item = {"id": f"wh{len(hooks.get(instance, []))}", "customHeaders": kw["custom_headers"], "url": kw["url"]}
        hooks.setdefault(instance, []).append(item)
        return {**item, "authType": "BEARER", "enabled": kw["enabled"]}

    def update(instance, webhook_id, **kw):
        for item in hooks.get(instance, []):
            if item["id"] == webhook_id:
                item["customHeaders"] = kw["custom_headers"]
                return {**item, "authType": "BEARER", "enabled": kw["enabled"]}
        return None

    monkeypatch.setattr(router, "list_instance_webhooks", lambda instance, reveal_secrets=False: [dict(i) for i in hooks.get(instance, [])])
    monkeypatch.setattr(router, "create_webhook", create)
    monkeypatch.setattr(router, "update_webhook", update)
    monkeypatch.setattr(router, "audit_event", lambda *a, **k: None)
    return hooks


def _body(channel: str | None) -> dict:
    headers = {"X-Botly-Channel-Id": channel} if channel else {}
    return {"url": "https://core.example/webhooks/gateway", "authType": "BEARER", "authConfig": {"token": "t"}, "customHeaders": headers}


# --- names -------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/instances/%76ictima/webhooks",  # decodes to "victima": Core's duplicate check compares the encoded form
        "/instances/victim%61/state",
        "/messages/%76ictima/timeline",
        "/instances/v%C3%ADctima/webhooks",
    ],
)
def test_percent_encoded_instance_names_are_rejected(client, store, path):
    response = client.get(path)

    assert response.status_code == 400
    assert response.json()["detail"] == "Nombre de instancia invalido"


@pytest.mark.parametrize("name", ["víctima", "ñandu", "café", "n²", "Victima"])
def test_names_outside_ascii_a_z_0_9_are_rejected(client, store, name):
    # httpx percent-encodes non-ASCII on the wire; the decoded-name branch is covered by the validator test.
    response = client.get(f"/instances/{name}/webhooks")

    assert response.status_code == 400


def test_a_plain_name_still_reaches_the_route(client, store):
    store["victima"] = [{"id": "wh0", "customHeaders": {"X-Botly-Channel-Id": CHANNEL_A}, "url": "u"}]

    response = client.get("/instances/victima/webhooks")

    assert response.status_code == 200


@pytest.mark.parametrize("value", ["víctima", "n²", "a-b", "", " a", "a\n", "%76"])
def test_shared_validator_accepts_only_ascii_lowercase_digits_and_underscore(value):
    from fastapi import HTTPException

    from app.core.instance_names import validate_instance_name

    with pytest.raises(HTTPException):
        validate_instance_name(value)
    assert validate_instance_name("connection_ab12") == "connection_ab12"


# --- webhook owner ---------------------------------------------------------------


def test_another_channel_cannot_overwrite_a_marked_webhook(client, store):
    store["victima"] = [{"id": "wh0", "customHeaders": {"X-Botly-Channel-Id": CHANNEL_A}, "url": "u"}]

    response = client.put("/instances/victima/webhooks/wh0", json=_body(CHANNEL_B))

    assert response.status_code == 409
    assert store["victima"][0]["customHeaders"] == {"X-Botly-Channel-Id": CHANNEL_A}


def test_another_channel_cannot_turn_off_a_marked_webhook(client, store):
    store["victima"] = [{"id": "wh0", "customHeaders": {"X-Botly-Channel-Id": CHANNEL_A}, "url": "u"}]

    response = client.put("/instances/victima/webhooks/wh0", json={**_body(CHANNEL_B), "enabled": False})

    assert response.status_code == 409


def test_an_update_without_the_mark_cannot_erase_it(client, store):
    store["victima"] = [{"id": "wh0", "customHeaders": {"X-Botly-Channel-Id": CHANNEL_A}, "url": "u"}]

    response = client.put("/instances/victima/webhooks/wh0", json=_body(None))

    assert response.status_code == 409


def test_another_channel_cannot_add_a_webhook_beside_a_marked_one(client, store):
    store["victima"] = [{"id": "wh0", "customHeaders": {"x-botly-channel-id": CHANNEL_A}, "url": "u"}]

    response = client.post("/instances/victima/webhooks", json=_body(CHANNEL_B))

    assert response.status_code == 409
    assert len(store["victima"]) == 1


def test_the_owner_channel_still_updates_its_webhook(client, store):
    store["propia"] = [{"id": "wh0", "customHeaders": {"X-Botly-Channel-Id": CHANNEL_A}, "url": "u"}]

    response = client.put("/instances/propia/webhooks/wh0", json={**_body(CHANNEL_A), "enabled": False})

    assert response.status_code == 200


def test_first_webhook_and_unmarked_legacy_webhooks_are_still_accepted(client, store):
    assert client.post("/instances/nueva/webhooks", json=_body(CHANNEL_A)).status_code == 200
    store["legacy"] = [{"id": "wh0", "customHeaders": {}, "url": "u"}]
    assert client.put("/instances/legacy/webhooks/wh0", json=_body(CHANNEL_A)).status_code == 200


def test_an_empty_duplicate_of_the_mark_does_not_hide_the_owner(client, store):
    store["victima"] = [{"id": "wh0", "customHeaders": {"x-botly-channel-id": "", "X-Botly-Channel-Id": CHANNEL_A}, "url": "u"}]

    response = client.put("/instances/victima/webhooks/wh0", json=_body(CHANNEL_B))

    assert response.status_code == 409


def test_a_request_with_two_different_marks_is_rejected(client, store):
    body = _body(CHANNEL_A)
    body["customHeaders"]["x-botly-channel-id"] = CHANNEL_B

    response = client.post("/instances/nueva/webhooks", json=body)

    assert response.status_code == 400
    assert "nueva" not in store


def test_a_stored_webhook_with_two_marks_matches_no_channel(client, store):
    store["victima"] = [{"id": "wh0", "customHeaders": {"X-Botly-Channel-Id": CHANNEL_A, "x-botly-channel-id": CHANNEL_B}, "url": "u"}]

    assert client.put("/instances/victima/webhooks/wh0", json=_body(CHANNEL_A)).status_code == 409
    assert client.put("/instances/victima/webhooks/wh0", json=_body(CHANNEL_B)).status_code == 409


@pytest.mark.parametrize("mark_header", ["X-Botly-Channel-Id", "x-botly-channel-id", "X-BOTLY-CHANNEL-ID"])
def test_listing_shows_only_the_channel_mark_and_masks_every_other_header(monkeypatch, tmp_path, mark_header):
    from app.services import instance_webhooks as service

    monkeypatch.setattr(service, "_storage_path", lambda: tmp_path / "instance_webhooks.json")
    service.create_webhook(
        "propia",
        name=None,
        url="https://core.example/webhooks/gateway",
        enabled=True,
        auth_type="BEARER",
        auth_config={"token": "secret-token"},
        custom_headers={mark_header: CHANNEL_A, "X-Botly-Contract-Version": "canonical-v1", "X-Api-Key": "secret-header"},
    )

    [item] = service.list_instance_webhooks("propia")

    assert item["customHeaders"][mark_header] == CHANNEL_A
    assert item["customHeaders"]["X-Botly-Contract-Version"] == service.REDACTED
    assert item["customHeaders"]["X-Api-Key"] == service.REDACTED
    assert item["authConfig"]["token"] == service.REDACTED
    assert "secret" not in str(item)


def test_dispatch_metrics_keeps_the_channel_mark_masked(client, monkeypatch):
    # Any panel session can read this route for any instance, so it must not hand out
    # another business's Core channel id the way the scoped listing does.
    from app.routers import webhooks as webhooks_router

    stored = [{"id": "wh0", "url": "https://core.example/webhooks/gateway", "customHeaders": {"X-Botly-Channel-Id": CHANNEL_A}}]
    monkeypatch.setattr(webhooks_router, "list_instance_webhooks", lambda instance, reveal_secrets=False: [dict(i) for i in stored])

    response = client.get("/webhooks/dispatch-metrics", params={"instance": "ajena"})

    assert response.status_code == 200
    headers = response.json()["webhooks"][0]["customHeaders"]
    assert headers == {"X-Botly-Channel-Id": "[REDACTED]"}
    assert CHANNEL_A not in response.text
