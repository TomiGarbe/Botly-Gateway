"""On Core's global key, a connection bound to a Core channel answers only to that channel.

A business that names another business's number by its runtime name (``/instances/<name>``) must
not add its own webhook there, turn the owner's webhook off or on, log the number out or revoke
its key. Panel sessions (operators) and unbound connections keep working as before.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app.middleware.auth as auth_middleware
from app.main import api
from app.routers import instance_webhooks as webhooks_router
from app.routers import instances as instances_router
from app.services import core_binding_guard as guard

KEY = "test-only-gateway-key"
OWNER = "11111111-1111-1111-1111-111111111111"
INTRUDER = "22222222-2222-2222-2222-222222222222"
BOUND = "numero_de_v"
# Bound, used through /connections/<id>: no webhook of its own on the runtime name yet.
BOUND_QUIET = "numero_de_v_sin_webhook"
UNBOUND = "numero_suelto"


class _Registry:
    def connection_record(self, name):
        if name in {BOUND, BOUND_QUIET}:
            return {"id": "conn-v", "core_channel": {"channelId": OWNER, "name": "V"}}
        if name == UNBOUND:
            return {"id": "conn-x"}
        return None


@pytest.fixture
def calls(monkeypatch):
    seen: list[tuple] = []
    monkeypatch.setattr(auth_middleware, "get_settings", lambda: SimpleNamespace(gateway_api_key=KEY))
    monkeypatch.setattr(guard, "get_connection_registry", lambda: _Registry())
    monkeypatch.setattr(guard, "audit_event", lambda *a, **k: None)
    monkeypatch.setattr(webhooks_router, "audit_event", lambda *a, **k: None)
    monkeypatch.setattr(instances_router, "audit_event", lambda *a, **k: None)

    hooks = {
        BOUND: [
            {"id": "wh-owner", "customHeaders": {"X-Botly-Channel-Id": OWNER}, "url": "https://core/inbound"},
            {"id": "wh-intruder", "customHeaders": {"X-Botly-Channel-Id": INTRUDER}, "url": "https://evil/inbound"},
        ],
        BOUND_QUIET: [],
        UNBOUND: [],
    }

    def item(instance, webhook_id, **extra):
        return {"id": webhook_id, "authType": "BEARER", "enabled": True, "url": "https://x", **extra}

    monkeypatch.setattr(
        webhooks_router, "list_instance_webhooks", lambda instance, reveal_secrets=False: [dict(i) for i in hooks.get(instance, [])]
    )
    monkeypatch.setattr(
        webhooks_router, "create_webhook",
        lambda instance, **kw: seen.append(("create", instance)) or item(instance, "wh-new", enabled=kw["enabled"]),
    )
    monkeypatch.setattr(
        webhooks_router, "update_webhook",
        lambda instance, webhook_id, **kw: seen.append(("update", instance, webhook_id)) or item(instance, webhook_id),
    )
    monkeypatch.setattr(
        webhooks_router, "set_webhook_enabled",
        lambda instance, webhook_id, enabled: seen.append(("enabled", instance, webhook_id, enabled)) or item(instance, webhook_id, enabled=enabled),
    )
    monkeypatch.setattr(
        webhooks_router, "set_webhook_filters",
        lambda instance, webhook_id, filters: seen.append(("filters", instance, webhook_id)) or item(instance, webhook_id),
    )
    monkeypatch.setattr(
        webhooks_router, "delete_webhook", lambda instance, webhook_id: seen.append(("delete", instance, webhook_id)) or True
    )

    async def disconnect(name):
        seen.append(("logout", name))
        return {}

    monkeypatch.setattr(instances_router, "_connection_manager", SimpleNamespace(disconnect=disconnect))
    monkeypatch.setattr(
        instances_router.instance_auth, "revoke_instance_key", lambda name: seen.append(("revoke", name)) or {"enabled": False}
    )
    return seen


def _core(channel: str | None = None) -> TestClient:
    headers = {"X-API-Key": KEY}
    if channel:
        headers["X-Botly-Channel-Id"] = channel
    return TestClient(api, headers=headers)


def _body(mark: str | None) -> dict:
    return {
        "url": "https://core.example/api/v1/webhook/inbound",
        "authType": "BEARER",
        "authConfig": {"token": "t"},
        "customHeaders": {"X-Botly-Channel-Id": mark} if mark else {},
    }


# --- webhooks ----------------------------------------------------------------------------------


def test_another_channel_cannot_add_its_webhook_to_a_bound_number(calls):
    response = _core(INTRUDER).post(f"/instances/{BOUND}/webhooks", json=_body(INTRUDER))

    assert response.status_code == 409
    assert calls == []


def test_another_channel_cannot_add_the_first_webhook_to_a_bound_number(calls):
    # The number is used through /connections/<id>: nothing on its runtime name names the owner.
    response = _core(INTRUDER).post(f"/instances/{BOUND_QUIET}/webhooks", json=_body(INTRUDER))

    assert response.status_code == 409
    assert calls == []


def test_the_bound_channel_adds_the_first_webhook(calls):
    assert _core(OWNER).post(f"/instances/{BOUND_QUIET}/webhooks", json=_body(OWNER)).status_code == 200
    assert calls == [("create", BOUND_QUIET)]


def test_a_channel_turns_off_its_own_webhook_on_a_bound_number_with_put(calls):
    # Core turns a webhook off with PUT (enabled false, mark kept): the intruder can stop its own.
    body = {**_body(INTRUDER), "enabled": False}
    assert _core(INTRUDER).put(f"/instances/{BOUND}/webhooks/wh-intruder", json=body).status_code == 200

    # But not turn it back on, nor turn the owner's off.
    assert _core(INTRUDER).put(f"/instances/{BOUND}/webhooks/wh-intruder", json=_body(INTRUDER)).status_code == 409
    assert _core(INTRUDER).put(f"/instances/{BOUND}/webhooks/wh-owner", json=body).status_code == 409
    assert calls == [("update", BOUND, "wh-intruder")]


def test_the_bound_channel_is_recognised_in_either_case(calls):
    response = _core(OWNER.upper()).post(f"/instances/{BOUND_QUIET}/webhooks", json=_body(OWNER.upper()))

    assert response.status_code == 200
    assert calls == [("create", BOUND_QUIET)]


def test_naming_no_channel_is_refused_on_a_bound_number(calls):
    response = _core().post(f"/instances/{BOUND}/webhooks", json=_body(OWNER))

    assert response.status_code == 409
    assert calls == []


def test_the_bound_channel_cannot_save_a_webhook_marked_for_another(calls):
    response = _core(OWNER).post(f"/instances/{BOUND}/webhooks", json=_body(INTRUDER))

    assert response.status_code == 409
    assert calls == []


def test_two_different_channels_in_the_header_are_refused(calls):
    headers = [("X-API-Key", KEY), ("X-Botly-Channel-Id", OWNER), ("X-Botly-Channel-Id", INTRUDER)]

    response = TestClient(api).put(f"/instances/{BOUND}/webhooks/wh-owner", json=_body(OWNER), headers=headers)

    assert response.status_code == 409
    assert calls == []


def test_the_bound_channel_still_saves_its_webhook(calls):
    assert _core(OWNER).put(f"/instances/{BOUND}/webhooks/wh-owner", json=_body(OWNER)).status_code == 200
    assert calls == [("update", BOUND, "wh-owner")]


def test_another_channel_cannot_rewrite_the_owner_webhook(calls):
    response = _core(INTRUDER).put(f"/instances/{BOUND}/webhooks/wh-owner", json=_body(OWNER))

    assert response.status_code == 409
    assert calls == []


@pytest.mark.parametrize("enabled", [True, False])
def test_another_channel_cannot_switch_the_owner_webhook(calls, enabled):
    response = _core(INTRUDER).patch(f"/instances/{BOUND}/webhooks/wh-owner/enabled", json={"enabled": enabled})

    assert response.status_code == 409
    assert calls == []


def test_a_channel_cannot_turn_on_its_own_webhook_on_a_number_bound_to_another(calls):
    response = _core(INTRUDER).patch(f"/instances/{BOUND}/webhooks/wh-intruder/enabled", json={"enabled": True})

    assert response.status_code == 409
    assert calls == []


def test_a_channel_may_turn_off_or_remove_its_own_webhook_anywhere(calls):
    client = _core(INTRUDER)

    assert client.patch(f"/instances/{BOUND}/webhooks/wh-intruder/enabled", json={"enabled": False}).status_code == 200
    assert client.delete(f"/instances/{BOUND}/webhooks/wh-intruder").status_code == 200
    assert calls == [("enabled", BOUND, "wh-intruder", False), ("delete", BOUND, "wh-intruder")]


def test_another_channel_cannot_remove_or_filter_the_owner_webhook(calls):
    client = _core(INTRUDER)

    assert client.delete(f"/instances/{BOUND}/webhooks/wh-owner").status_code == 409
    assert client.patch(f"/instances/{BOUND}/webhooks/wh-owner/filters", json={"business": False}).status_code == 409
    assert calls == []


# --- logout and key ----------------------------------------------------------------------------


@pytest.mark.parametrize("channel", [INTRUDER, None])
def test_only_the_bound_channel_logs_the_number_out_or_revokes_its_key(calls, channel):
    client = _core(channel)

    assert client.delete(f"/instances/{BOUND}/logout").status_code == 409
    assert client.delete(f"/instances/{BOUND}/api-key").status_code == 409
    assert calls == []


def test_the_bound_channel_logs_its_number_out_and_revokes_its_key(calls):
    client = _core(OWNER)

    assert client.delete(f"/instances/{BOUND}/logout").status_code == 200
    assert client.delete(f"/instances/{BOUND}/api-key").status_code == 200
    assert calls == [("logout", BOUND), ("revoke", BOUND)]


# --- what keeps working ------------------------------------------------------------------------


def test_an_unbound_connection_keeps_the_previous_rules(calls):
    client = _core()

    assert client.post(f"/instances/{UNBOUND}/webhooks", json=_body(INTRUDER)).status_code == 200
    assert client.delete(f"/instances/{UNBOUND}/logout").status_code == 200
    assert client.delete(f"/instances/{UNBOUND}/api-key").status_code == 200
    assert calls == [("create", UNBOUND), ("logout", UNBOUND), ("revoke", UNBOUND)]


def test_a_panel_session_is_not_limited_by_the_binding(calls, monkeypatch):
    operator = SimpleNamespace(id="u1", role="admin", email="op@example.test")
    monkeypatch.setattr(auth_middleware, "get_auth_service", lambda: SimpleNamespace(current_user=lambda cookie: operator))
    monkeypatch.setattr(auth_middleware, "reviewer_endpoint_allowed", lambda request: True)
    client = TestClient(api)

    assert client.patch(f"/instances/{BOUND}/webhooks/wh-owner/enabled", json={"enabled": False}).status_code == 200
    assert client.delete(f"/instances/{BOUND}/logout").status_code == 200
    assert calls == [("enabled", BOUND, "wh-owner", False), ("logout", BOUND)]


def test_the_guard_reads_the_binding_of_the_connection(monkeypatch):
    monkeypatch.setattr(guard, "get_connection_registry", lambda: _Registry())

    assert guard.bound_channel_id(BOUND) == OWNER
    assert guard.bound_channel_id(UNBOUND) == ""
    assert guard.bound_channel_id("no_existe") == ""
