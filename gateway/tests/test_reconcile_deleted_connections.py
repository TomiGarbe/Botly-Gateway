"""At startup the Gateway removes keys and webhooks of connections that were deleted."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app import main
from app.services import instance_auth, instance_webhooks
from app.services.connection_registry import ConnectionRegistry
from app.services.connections import ConnectionService
from app.services.credential_manager import CredentialManager

NAMES = ("gone", "current", "unregistered")


class _Credentials:
    def __init__(self, *names: str) -> None:
        self.names = names

    def official_store_is_readable(self) -> bool:
        return True

    def get_official_credentials_info(self, name: str):
        return object() if name in self.names else None


@pytest.fixture
def registry(monkeypatch, tmp_path):
    settings = SimpleNamespace(
        instance_api_keys_path=str(tmp_path / "keys.json"),
        instance_api_keys_encryption_key="k",
        instance_webhooks_path=str(tmp_path / "webhooks.json"),
        instance_webhooks_encryption_key="k",
        gateway_api_key="gateway-key",
        webhook_dispatch_history_limit=30,
    )
    for module in (instance_auth, instance_webhooks):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    for name in NAMES:
        instance_auth.create_or_regenerate_instance_key(name)
        instance_webhooks.create_webhook(
            name, name="Core", url="https://core.example.test/inbound", enabled=True,
            auth_type="NONE", auth_config=None, custom_headers=None,
        )
    registry = ConnectionRegistry(tmp_path / "registry.json")
    for name in ("gone", "current"):
        registry.save_connection_record(name, {"id": f"id-{name}", "legacy_name": name, "client_id": "c"})
    registry.delete_connection_record("id-gone")
    return registry


def _service(registry, *official: str) -> ConnectionService:
    return ConnectionService(SimpleNamespace(), registry, credentials=_Credentials(*official))


def _left() -> set[str]:
    keys = {name for name in NAMES if instance_auth.get_instance_key_info(name)["hasApiKey"]}
    assert keys == {name for name in NAMES if instance_webhooks.list_instance_webhooks(name)}
    return keys


def test_only_deleted_connections_lose_their_key_and_webhooks(registry) -> None:
    service = _service(registry)
    assert service.reconcile_deleted_connections({"current"}) == {"api_keys": 1, "webhooks": 1, "kept": 0, "failed": 0}
    assert _left() == {"current", "unregistered"}
    assert service.reconcile_deleted_connections({"current"}) == {"api_keys": 0, "webhooks": 0, "kept": 0, "failed": 0}


def test_a_deleted_name_in_use_again_is_kept(registry) -> None:
    assert _service(registry).reconcile_deleted_connections({"gone"})["kept"] == 1
    assert _service(registry, "gone").reconcile_deleted_connections(set())["kept"] == 1
    registry.save_connection_record("gone", {"id": "id-new", "legacy_name": "gone", "client_id": "c"})
    _service(registry).reconcile_deleted_connections(set())
    assert _left() == set(NAMES)


def test_a_name_outside_the_evolution_scope_is_kept(registry, monkeypatch) -> None:
    scoped = SimpleNamespace(evolution_instance_scope="", evolution_excluded_instances="gone")
    monkeypatch.setattr("app.adapters.evolution.adapter.get_settings", lambda: scoped)
    assert _service(registry).reconcile_deleted_connections({"current"})["kept"] == 1
    assert _left() == set(NAMES)


@pytest.mark.parametrize("content, removed", [(None, True), ('{"official": {}}', True), ("{broken", False), ("[]", False)])
def test_an_unreadable_credential_store_removes_nothing(registry, monkeypatch, tmp_path, content, removed) -> None:
    path = tmp_path / "credentials.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    monkeypatch.setattr("app.services.credential_manager.get_settings", lambda: SimpleNamespace(official_credentials_path=str(path)))
    service = ConnectionService(SimpleNamespace(), registry, credentials=CredentialManager())
    if removed:
        service.reconcile_deleted_connections({"current"})
    else:
        with pytest.raises(RuntimeError, match="unreadable"):
            service.reconcile_deleted_connections({"current"})
    assert _left() == ({"current", "unregistered"} if removed else set(NAMES))


@pytest.mark.parametrize("content", [None, "{broken", "[]"])
def test_a_missing_or_unreadable_registry_removes_nothing(registry, tmp_path, content) -> None:
    path = tmp_path / "registry.json"
    path.unlink()
    if content is not None:
        path.write_text(content, encoding="utf-8")
    _service(registry).reconcile_deleted_connections(set())
    assert _left() == set(NAMES)


def test_one_failing_step_does_not_block_the_other(registry, monkeypatch) -> None:
    def broken(_name):
        raise OSError("disk full")

    monkeypatch.setattr("app.services.connections.delete_instance_key_record", broken)
    assert _service(registry).reconcile_deleted_connections(set()) == {"api_keys": 0, "webhooks": 1, "kept": 0, "failed": 1}


def _start(monkeypatch, registry, instances) -> None:
    async def list_instances():
        if isinstance(instances, Exception):
            raise instances
        return instances

    async def configured(_name):
        return True

    monkeypatch.setattr(main, "_connection_manager", SimpleNamespace(list_instances=list_instances))
    monkeypatch.setattr(main, "_connection_service", _service(registry))
    monkeypatch.setattr(main.instances, "_configure_webhook_if_needed", configured)
    asyncio.run(main._startup_recovery())


def test_startup_reconciles_with_the_live_instances(registry, monkeypatch) -> None:
    _start(monkeypatch, registry, [{"instanceName": "current", "connectionStatus": "open"}])
    assert _left() == {"current", "unregistered"}


@pytest.mark.parametrize("instances", [RuntimeError("evolution down"), [], {"error": "x"}, [{"unexpected": True}]])
def test_startup_without_a_complete_instance_list_removes_nothing(registry, monkeypatch, instances) -> None:
    _start(monkeypatch, registry, instances)
    assert _left() == set(NAMES)


def test_a_failing_reconciliation_does_not_stop_the_startup(registry, monkeypatch) -> None:
    def broken():
        raise OSError("disk full")

    monkeypatch.setattr(registry, "deleted_runtime_names", broken)
    _start(monkeypatch, registry, [{"instanceName": "current", "connectionStatus": "open"}])
    assert _left() == set(NAMES)
