"""Core revokes a deleted business's instance key with the Gateway's global key."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app.middleware.auth as auth_middleware
from app.main import api
from app.routers import instances as router

KEY = "test-only-gateway-key"


@pytest.fixture
def calls(monkeypatch):
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(auth_middleware, "get_settings", lambda: SimpleNamespace(gateway_api_key=KEY))
    monkeypatch.setattr(router.instance_auth, "revoke_instance_key", lambda name: seen.append(("revoke", name)) or {"enabled": False})
    monkeypatch.setattr(
        router.instance_auth,
        "create_or_regenerate_instance_key",
        lambda name, instance_id: seen.append(("regenerate", name)) or {"enabled": True},
    )
    return seen


def test_global_key_revokes_an_instance_key(calls):
    response = TestClient(api, headers={"X-API-Key": KEY}).delete("/instances/negocio_borrado/api-key")

    assert response.status_code == 200
    assert calls == [("revoke", "negocio_borrado")]


@pytest.mark.parametrize(("method", "path"), [("post", "/instances/n1/api-key/regenerate"), ("post", "/instances/n1/api-key/enable")])
def test_global_key_passes_the_other_admin_key_routes(calls, method, path):
    assert getattr(TestClient(api, headers={"X-API-Key": KEY}), method)(path).status_code == 200
    assert calls == [("regenerate", "n1")]


@pytest.mark.parametrize(
    "state",
    [
        SimpleNamespace(auth_method="instance_api_key", auth_instance="n1"),
        SimpleNamespace(auth_method="restricted_key", auth_instance="n1"),
        SimpleNamespace(user={"id": "u1"}),
        SimpleNamespace(),
    ],
)
def test_anything_but_the_global_key_is_not_admin(state):
    assert router._is_admin(SimpleNamespace(state=state)) is False


def test_without_any_key_the_route_is_refused(calls):
    response = TestClient(api).delete("/instances/n1/api-key")

    assert response.status_code == 401
    assert calls == []


def test_a_revoked_key_stays_revoked_until_enabled_or_regenerated(monkeypatch, tmp_path):
    from app.services import instance_auth

    monkeypatch.setattr(instance_auth, "_storage_path", lambda: tmp_path / "instance_keys.json")
    first = instance_auth.create_or_regenerate_instance_key("negocio_borrado", instance_id="negocio_borrado")
    instance_auth.revoke_instance_key("negocio_borrado")

    # Listing instances and opening the key screen call this; it must not issue a new key.
    instance_auth.ensure_instance_key("negocio_borrado", instance_id="negocio_borrado")

    info = instance_auth.get_instance_key_info("negocio_borrado")
    assert info["enabled"] is False and info["hasApiKey"] is False
    assert instance_auth.authenticate_instance_token(first["apiKey"]) is None
    assert instance_auth.create_or_regenerate_instance_key("negocio_borrado")["enabled"] is True


def test_an_instance_without_a_key_still_gets_one(monkeypatch, tmp_path):
    from app.services import instance_auth

    monkeypatch.setattr(instance_auth, "_storage_path", lambda: tmp_path / "instance_keys.json")

    assert instance_auth.ensure_instance_key("nueva")["created"] is True
    assert instance_auth.get_instance_key_info("nueva")["enabled"] is True


def test_revoking_a_name_without_a_key_does_not_block_its_reuse(monkeypatch, tmp_path):
    from app.services import instance_auth

    monkeypatch.setattr(instance_auth, "_storage_path", lambda: tmp_path / "instance_keys.json")

    # Core may delete the instance (and its key record) before revoking the key.
    assert instance_auth.revoke_instance_key("reusada")["enabled"] is False
    assert instance_auth.ensure_instance_key("reusada")["created"] is True
    assert instance_auth.get_instance_key_info("reusada")["enabled"] is True
