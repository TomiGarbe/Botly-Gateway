"""A WhatsApp number is bound to the Core channel that first turns a webhook on in it.

Owner's decision (2026-12-15, option B): the Gateway binds the connection the first time Core,
on its global key, saves an enabled webhook for a channel there. From then on the binding guard
(test_core_binding_guard.py) lets only that channel act on the number. The binding moves with the
channel when Core turns its webhook off on the old number and on on a new one, and goes away when
the channel removes its last webhook there (or logs out a number where it has none left). Bindings that Core's
control-plane made (Instagram, groups) are never moved or removed by a sync.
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
from app.services.connection_registry import ConnectionRegistry

KEY = "test-only-gateway-key"
OWNER = "11111111-1111-1111-1111-111111111111"
INTRUDER = "22222222-2222-2222-2222-222222222222"
NUMBER = "numero_nuevo"
OTHER_NUMBER = "numero_viejo"
INSTAGRAM = "cuenta_ig"


def _record(name: str, connection_id: str, *, channel: str = "whatsapp", core_channel=None) -> dict:
    return {
        "id": connection_id,
        "legacy_name": name,
        "client_id": "client-1",
        "provider_id": "evolution" if channel == "whatsapp" else "meta",
        "channel_id": channel,
        "core_channel": core_channel,
    }


@pytest.fixture
def env(monkeypatch, tmp_path):
    registry = ConnectionRegistry(tmp_path / "registry.json")
    registry.save_connection_record(NUMBER, _record(NUMBER, "conn-new"))
    registry.save_connection_record(OTHER_NUMBER, _record(OTHER_NUMBER, "conn-old"))
    registry.save_connection_record(INSTAGRAM, _record(INSTAGRAM, "conn-ig", channel="instagram"))
    hooks: dict[str, list[dict]] = {NUMBER: [], OTHER_NUMBER: [], INSTAGRAM: []}
    seen: list[tuple] = []

    monkeypatch.setattr(auth_middleware, "get_settings", lambda: SimpleNamespace(gateway_api_key=KEY))
    monkeypatch.setattr(guard, "get_connection_registry", lambda: registry)
    for module in (guard, webhooks_router, instances_router):
        monkeypatch.setattr(module, "audit_event", lambda *a, **k: None)

    def listed(instance, reveal_secrets=False):
        return [dict(item) for item in hooks.get(instance, [])]

    def create(instance, **kw):
        item = {"id": f"wh-{len(hooks[instance]) + 1}", "authType": "BEARER", "enabled": kw["enabled"],
                "url": kw["url"], "customHeaders": dict(kw["custom_headers"])}
        hooks[instance].append(item)
        return dict(item)

    def update(instance, webhook_id, **kw):
        for item in hooks.get(instance, []):
            if item["id"] == webhook_id:
                item.update(enabled=kw["enabled"], customHeaders=dict(kw["custom_headers"]))
                return dict(item)
        return None

    def switch(instance, webhook_id, enabled):
        for item in hooks.get(instance, []):
            if item["id"] == webhook_id:
                item["enabled"] = enabled
                return dict(item)
        return None

    def delete(instance, webhook_id):
        before = len(hooks.get(instance, []))
        hooks[instance] = [item for item in hooks.get(instance, []) if item["id"] != webhook_id]
        return len(hooks[instance]) < before

    monkeypatch.setattr(webhooks_router, "list_instance_webhooks", listed)
    monkeypatch.setattr(guard, "list_instance_webhooks", listed)
    monkeypatch.setattr(webhooks_router, "create_webhook", create)
    monkeypatch.setattr(webhooks_router, "update_webhook", update)
    monkeypatch.setattr(webhooks_router, "delete_webhook", delete)
    monkeypatch.setattr(webhooks_router, "set_webhook_enabled", switch)

    async def disconnect(name):
        seen.append(("logout", name))
        return {}

    monkeypatch.setattr(instances_router, "_connection_manager", SimpleNamespace(disconnect=disconnect))
    return SimpleNamespace(registry=registry, hooks=hooks, seen=seen)


class _ProviderError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__("provider said no")
        self.status_code = status_code


def _core(channel: str | None = None) -> TestClient:
    headers = {"X-API-Key": KEY}
    if channel:
        headers["X-Botly-Channel-Id"] = channel
    return TestClient(api, headers=headers)


def _body(mark: str | None, *, enabled: bool = True) -> dict:
    return {
        "url": "https://core.example/api/v1/webhook/inbound",
        "authType": "BEARER",
        "authConfig": {"token": "t"},
        "enabled": enabled,
        "customHeaders": {"X-Botly-Channel-Id": mark} if mark else {},
    }


def _bound(env, name: str) -> str:
    binding = env.registry.connection_record(name).get("core_channel")
    return (binding or {}).get("channelId", "")


# --- binding on the first sync -----------------------------------------------------------------


def test_the_first_core_sync_binds_the_number_and_then_keeps_others_out(env):
    assert _core(OWNER).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER)).status_code == 200

    binding = env.registry.connection_record(NUMBER)["core_channel"]
    assert binding["channelId"] == OWNER
    assert binding["source"] == "core_sync"
    # The guard now refuses another business on the same number.
    assert _core(INTRUDER).post(f"/instances/{NUMBER}/webhooks", json=_body(INTRUDER)).status_code == 409
    assert _core(INTRUDER).delete(f"/instances/{NUMBER}/logout").status_code == 409
    assert env.seen == []


def test_turning_a_webhook_on_with_put_binds_too(env):
    _core(OWNER).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER, enabled=False))
    assert _bound(env, NUMBER) == ""

    assert _core(OWNER).put(f"/instances/{NUMBER}/webhooks/wh-1", json=_body(OWNER)).status_code == 200
    assert _bound(env, NUMBER) == OWNER


def test_the_channel_is_stored_in_lower_case(env):
    _core(OWNER.upper()).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER.upper()))

    assert _bound(env, NUMBER) == OWNER


@pytest.mark.parametrize(
    "header, mark, enabled",
    [
        (None, OWNER, True),  # names no channel
        (INTRUDER, OWNER, True),  # header and mark disagree
        (OWNER, None, True),  # a webhook without the mark
        (OWNER, OWNER, False),  # a webhook saved off
    ],
)
def test_nothing_is_bound_unless_core_turns_on_a_webhook_of_the_channel_it_names(env, header, mark, enabled):
    _core(header).post(f"/instances/{NUMBER}/webhooks", json=_body(mark, enabled=enabled))

    assert _bound(env, NUMBER) == ""


def test_a_panel_session_does_not_bind(env, monkeypatch):
    operator = SimpleNamespace(id="u1", role="admin", email="op@example.test")
    monkeypatch.setattr(auth_middleware, "get_auth_service", lambda: SimpleNamespace(current_user=lambda cookie: operator))
    monkeypatch.setattr(auth_middleware, "reviewer_endpoint_allowed", lambda request: True)

    response = TestClient(api, headers={"X-Botly-Channel-Id": OWNER}).post(
        f"/instances/{NUMBER}/webhooks", json=_body(OWNER)
    )

    assert response.status_code == 200
    assert _bound(env, NUMBER) == ""


def test_only_whatsapp_connections_are_bound_by_a_sync(env):
    _core(OWNER).post(f"/instances/{INSTAGRAM}/webhooks", json=_body(OWNER))

    assert _bound(env, INSTAGRAM) == ""


def test_a_binding_of_the_control_plane_is_never_replaced(env):
    env.registry.update_connection_record("conn-new", {"core_channel": {"channelId": OWNER, "bindingId": "b-1"}})

    _core(OWNER).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER))

    assert env.registry.connection_record(NUMBER)["core_channel"] == {"channelId": OWNER, "bindingId": "b-1"}


# --- one number per channel --------------------------------------------------------------------


def test_a_channel_still_on_another_number_does_not_bind_a_second_one(env):
    _core(OWNER).post(f"/instances/{OTHER_NUMBER}/webhooks", json=_body(OWNER))

    assert _core(OWNER).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER)).status_code == 200

    assert _bound(env, OTHER_NUMBER) == OWNER
    assert _bound(env, NUMBER) == ""


def test_the_binding_moves_with_the_channel_to_its_new_number(env):
    _core(OWNER).post(f"/instances/{OTHER_NUMBER}/webhooks", json=_body(OWNER))
    # Core changes the channel's number: it turns the old webhook off, then syncs the new number.
    assert _core(OWNER).put(f"/instances/{OTHER_NUMBER}/webhooks/wh-1", json=_body(OWNER, enabled=False)).status_code == 200

    _core(OWNER).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER))

    assert _bound(env, NUMBER) == OWNER
    assert _bound(env, OTHER_NUMBER) == ""


def test_a_control_plane_binding_of_the_channel_elsewhere_is_left_and_nothing_new_is_bound(env):
    env.registry.update_connection_record("conn-old", {"core_channel": {"channelId": OWNER, "bindingId": "b-1"}})

    _core(OWNER).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER))

    assert _bound(env, OTHER_NUMBER) == OWNER
    assert _bound(env, NUMBER) == ""


# --- release -----------------------------------------------------------------------------------


def test_removing_the_channel_last_webhook_releases_the_number(env):
    client = _core(OWNER)
    client.post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER))
    client.post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER, enabled=False))

    assert client.delete(f"/instances/{NUMBER}/webhooks/wh-1").status_code == 200
    assert _bound(env, NUMBER) == OWNER  # another webhook of the channel is still there

    assert client.delete(f"/instances/{NUMBER}/webhooks/wh-2").status_code == 200
    assert _bound(env, NUMBER) == ""
    # The number is free for the next business that connects it.
    assert _core(INTRUDER).post(f"/instances/{NUMBER}/webhooks", json=_body(INTRUDER)).status_code == 200
    assert _bound(env, NUMBER) == INTRUDER


def test_another_channel_removing_its_own_webhook_does_not_release_the_number(env):
    assert _core(OWNER).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER)).status_code == 200
    # A webhook left behind by another channel (from before the binding).
    env.hooks[NUMBER].append({"id": "wh-x", "enabled": False, "customHeaders": {"X-Botly-Channel-Id": INTRUDER}})

    assert _core(INTRUDER).delete(f"/instances/{NUMBER}/webhooks/wh-x").status_code == 200

    assert _bound(env, NUMBER) == OWNER


def test_turning_the_webhook_off_keeps_the_binding(env):
    _core(OWNER).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER))

    _core(OWNER).put(f"/instances/{NUMBER}/webhooks/wh-1", json=_body(OWNER, enabled=False))

    assert _bound(env, NUMBER) == OWNER


def test_a_logout_releases_the_number_only_when_the_channel_has_no_webhook_left(env):
    _core(OWNER).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER))
    assert _bound(env, NUMBER) == OWNER

    # Core removes the channel's webhook before logging out; with the webhook still there it stays.
    assert _core(OWNER).delete(f"/instances/{NUMBER}/logout").status_code == 200
    assert _bound(env, NUMBER) == OWNER

    env.hooks[NUMBER].clear()  # e.g. an operator removed it from the panel
    assert _core(OWNER).delete(f"/instances/{NUMBER}/logout").status_code == 200

    assert env.seen == [("logout", NUMBER), ("logout", NUMBER)]
    assert _bound(env, NUMBER) == ""


def test_a_logout_the_provider_already_closed_releases_too(env, monkeypatch):
    _core(OWNER).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER))
    env.hooks[NUMBER].clear()

    async def gone(name):
        raise _ProviderError(404)

    monkeypatch.setattr(instances_router, "_connection_manager", SimpleNamespace(disconnect=gone))

    assert _core(OWNER).delete(f"/instances/{NUMBER}/logout").status_code == 200
    assert _bound(env, NUMBER) == ""


def test_a_control_plane_binding_survives_removal_and_logout(env):
    binding = {"channelId": OWNER, "bindingId": "b-1"}
    env.registry.update_connection_record("conn-new", {"core_channel": binding})
    env.hooks[NUMBER].append({"id": "wh-1", "enabled": True, "customHeaders": {"X-Botly-Channel-Id": OWNER}})

    assert _core(OWNER).delete(f"/instances/{NUMBER}/webhooks/wh-1").status_code == 200
    assert _core(OWNER).delete(f"/instances/{NUMBER}/logout").status_code == 200

    assert env.registry.connection_record(NUMBER)["core_channel"] == binding


def test_a_failing_binding_never_fails_the_sync(env, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(env.registry, "bind_core_channel_from_sync", broken)

    assert _core(OWNER).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER)).status_code == 200
    assert _bound(env, NUMBER) == ""


# --- more edges --------------------------------------------------------------------------------


def test_turning_a_webhook_on_with_patch_binds_too(env):
    env.hooks[NUMBER].append({"id": "wh-1", "enabled": False, "customHeaders": {"X-Botly-Channel-Id": OWNER}})

    assert _core(OWNER).patch(f"/instances/{NUMBER}/webhooks/wh-1/enabled", json={"enabled": True}).status_code == 200

    assert _bound(env, NUMBER) == OWNER


def test_patch_on_a_webhook_of_another_channel_binds_nothing(env):
    env.hooks[NUMBER].append({"id": "wh-1", "enabled": False, "customHeaders": {"X-Botly-Channel-Id": INTRUDER}})

    _core(OWNER).patch(f"/instances/{NUMBER}/webhooks/wh-1/enabled", json={"enabled": True})

    assert _bound(env, NUMBER) == ""


def test_two_different_marks_bind_nothing(env):
    body = _body(OWNER)
    body["customHeaders"] = {"X-Botly-Channel-Id": OWNER, "x-botly-channel-id": INTRUDER}

    assert _core(OWNER).post(f"/instances/{NUMBER}/webhooks", json=body).status_code == 400
    assert _bound(env, NUMBER) == ""


def test_the_binding_moves_whatever_the_case_of_the_channel(env):
    _core(OWNER).post(f"/instances/{OTHER_NUMBER}/webhooks", json=_body(OWNER))
    _core(OWNER.upper()).put(f"/instances/{OTHER_NUMBER}/webhooks/wh-1", json=_body(OWNER.upper(), enabled=False))

    _core(OWNER.upper()).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER.upper()))

    assert _bound(env, NUMBER) == OWNER
    assert _bound(env, OTHER_NUMBER) == ""


def _race(env, monkeypatch, winner):
    """Another channel binds the number between the guard and the binding."""
    original = env.registry.bind_core_channel_from_sync

    def raced(name, binding, **kwargs):
        env.registry.update_connection_record("conn-new", {"core_channel": {"channelId": winner, "source": "core_sync"}})
        return original(name, binding, **kwargs)

    monkeypatch.setattr(env.registry, "bind_core_channel_from_sync", raced)


def test_a_channel_that_got_the_number_first_removes_the_webhook_just_created(env, monkeypatch):
    _race(env, monkeypatch, INTRUDER)

    assert _core(OWNER).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER)).status_code == 409

    assert _bound(env, NUMBER) == INTRUDER
    assert env.hooks[NUMBER] == []  # nothing left that would block the winner


def test_a_channel_that_got_the_number_first_turns_a_webhook_turned_on_off_again(env, monkeypatch):
    env.hooks[NUMBER].append({"id": "wh-1", "enabled": False, "customHeaders": {"X-Botly-Channel-Id": OWNER}})
    _race(env, monkeypatch, INTRUDER)

    assert _core(OWNER).patch(f"/instances/{NUMBER}/webhooks/wh-1/enabled", json={"enabled": True}).status_code == 409

    assert _bound(env, NUMBER) == INTRUDER
    assert env.hooks[NUMBER][0]["enabled"] is False


def test_a_binding_without_channel_is_left_alone_and_the_webhook_stays(env):
    env.registry.update_connection_record("conn-new", {"core_channel": {"credentialRef": "cred-1"}})

    assert _core(OWNER).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER)).status_code == 200

    assert env.registry.connection_record("numero_nuevo")["core_channel"] == {"credentialRef": "cred-1"}
    assert env.hooks[NUMBER][0]["enabled"] is True


def test_an_unreadable_old_number_keeps_its_binding_and_does_not_block_others(env, monkeypatch):
    _core(OWNER).post(f"/instances/{OTHER_NUMBER}/webhooks", json=_body(OWNER))
    _core(OWNER).put(f"/instances/{OTHER_NUMBER}/webhooks/wh-1", json=_body(OWNER, enabled=False))
    listed = guard.list_instance_webhooks

    def flaky(instance, reveal_secrets=False):
        if instance == OTHER_NUMBER:
            raise OSError("store unreadable")
        return listed(instance, reveal_secrets=reveal_secrets)

    monkeypatch.setattr(guard, "list_instance_webhooks", flaky)

    _core(OWNER).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER))
    assert _bound(env, OTHER_NUMBER) == OWNER  # not moved: the old number could not be read
    assert _bound(env, NUMBER) == ""

    env.registry.save_connection_record("otro_numero", _record("otro_numero", "conn-3"))
    env.hooks["otro_numero"] = []
    _core(INTRUDER).post("/instances/otro_numero/webhooks", json=_body(INTRUDER))
    assert _bound(env, "otro_numero") == INTRUDER


# --- attacks by another business on Core's key -------------------------------------------------


def test_another_channel_cannot_turn_off_the_owner_webhook_nor_log_out(env):
    _core(OWNER).post(f"/instances/{NUMBER}/webhooks", json=_body(OWNER))
    intruder = _core(INTRUDER)

    assert intruder.patch(f"/instances/{NUMBER}/webhooks/wh-1/enabled", json={"enabled": False}).status_code == 409
    assert intruder.put(f"/instances/{NUMBER}/webhooks/wh-1", json=_body(OWNER, enabled=False)).status_code == 409
    assert intruder.delete(f"/instances/{NUMBER}/webhooks/wh-1").status_code == 409
    assert intruder.delete(f"/instances/{NUMBER}/logout").status_code == 409

    assert env.hooks[NUMBER][0]["enabled"] is True
    assert env.seen == []
    assert _bound(env, NUMBER) == OWNER


def test_another_channel_syncing_elsewhere_never_moves_the_owner_binding(env):
    _core(OWNER).post(f"/instances/{OTHER_NUMBER}/webhooks", json=_body(OWNER))
    # The owner's webhook on its number is off (e.g. the channel was deactivated).
    _core(OWNER).put(f"/instances/{OTHER_NUMBER}/webhooks/wh-1", json=_body(OWNER, enabled=False))

    assert _core(INTRUDER).post(f"/instances/{NUMBER}/webhooks", json=_body(INTRUDER)).status_code == 200

    assert _bound(env, OTHER_NUMBER) == OWNER
    assert _bound(env, NUMBER) == INTRUDER
