"""Deleting a connection removes what the Gateway keeps under its runtime name."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.services import connection_metadata, instance_auth, instance_webhooks
from app.services.connection_registry import ConnectionRegistry
from app.services.connections import ConnectionNotFoundError, ConnectionService

RUNTIME = "migrated_support"


class _Runtime:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def list_instances(self) -> list[dict]:
        return [] if self.deleted else [{"instanceName": RUNTIME, "instanceId": "legacy-connection-01", "integration": "WHATSAPP-BAILEYS", "connectionStatus": "open"}]

    async def delete(self, name: str) -> dict:
        self.deleted.append(name)
        return {"ok": True}


class _Credentials:
    def __init__(self, *, fail: bool = False) -> None:
        self.deleted: list[str] = []
        self.fail = fail

    def delete_official_credentials(self, instance_name: str) -> None:
        if self.fail:
            raise OSError("disk full")
        self.deleted.append(instance_name)


def _stores(monkeypatch, tmp_path):
    settings = SimpleNamespace(
        instance_api_keys_path=str(tmp_path / "keys.json"),
        instance_api_keys_encryption_key="k",
        instance_api_keys_previous_encryption_key="",
        instance_webhooks_path=str(tmp_path / "webhooks.json"),
        instance_webhooks_encryption_key="k",
        instance_webhooks_previous_encryption_key="",
        connection_metadata_path=str(tmp_path / "metadata.json"),
        gateway_api_key="gateway-key",
        webhook_dispatch_history_limit=30,
    )
    for module in (instance_auth, instance_webhooks, connection_metadata):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    for name in (RUNTIME, "other_runtime"):
        instance_auth.create_or_regenerate_instance_key(name)
        instance_webhooks.create_webhook(
            name, name="Core", url="https://dev.example.test/api/v1/webhook/inbound", enabled=True,
            auth_type="BEARER", auth_config={"token": f"{name}-secret"}, custom_headers=None,
        )
    (tmp_path / "metadata.json").write_text(json.dumps({RUNTIME: {"label": "x"}, "other_runtime": {"label": "y"}}), encoding="utf-8")


def _delete(tmp_path, credentials):
    runtime = _Runtime()
    service = ConnectionService(runtime, ConnectionRegistry(tmp_path / "registry.json"), credentials=credentials)
    [connection] = asyncio.run(service.list_connections())
    asyncio.run(service.delete_connection(connection.id))
    return runtime


def test_deleting_a_connection_removes_its_key_webhooks_metadata_and_credentials(monkeypatch, tmp_path) -> None:
    _stores(monkeypatch, tmp_path)
    credentials = _Credentials()

    runtime = _delete(tmp_path, credentials)

    assert runtime.deleted == [RUNTIME]
    assert instance_auth.get_instance_key_info(RUNTIME)["hasApiKey"] is False
    assert instance_webhooks.list_instance_webhooks(RUNTIME) == []
    assert RUNTIME not in json.loads((tmp_path / "metadata.json").read_text(encoding="utf-8"))
    assert credentials.deleted == [RUNTIME]
    # Other runtimes keep everything.
    assert instance_auth.get_instance_key_info("other_runtime")["hasApiKey"] is True
    assert len(instance_webhooks.list_instance_webhooks("other_runtime")) == 1
    assert "other_runtime" in json.loads((tmp_path / "metadata.json").read_text(encoding="utf-8"))


def test_a_failing_cleanup_step_does_not_block_the_others(monkeypatch, tmp_path) -> None:
    _stores(monkeypatch, tmp_path)

    def broken(_name):
        raise OSError("disk full")

    # The first step fails; every later one must still run.
    monkeypatch.setattr("app.services.connections.delete_instance_key_record", broken)
    credentials = _Credentials()
    _delete(tmp_path, credentials)

    assert instance_webhooks.list_instance_webhooks(RUNTIME) == []
    assert RUNTIME not in json.loads((tmp_path / "metadata.json").read_text(encoding="utf-8"))
    assert credentials.deleted == [RUNTIME]


def test_cleanup_does_not_run_when_the_registry_delete_fails(monkeypatch, tmp_path) -> None:
    _stores(monkeypatch, tmp_path)
    registry = ConnectionRegistry(tmp_path / "registry.json")
    service = ConnectionService(_Runtime(), registry, credentials=_Credentials())
    [connection] = asyncio.run(service.list_connections())
    monkeypatch.setattr(registry, "delete_connection_record", lambda _connection_id: None)

    with pytest.raises(ConnectionNotFoundError):
        asyncio.run(service.delete_connection(connection.id))
    assert instance_auth.get_instance_key_info(RUNTIME)["hasApiKey"] is True
