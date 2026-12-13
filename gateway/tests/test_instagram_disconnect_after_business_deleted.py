"""Deleting a business in Core removes its Gateway tenant: the Instagram connection must
still be disconnected here (and its credentials dropped) when Core's revoke answers 403/404."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.routers import connections as router
from app.services.core_control_plane import CoreControlPlaneError


class _Service:
    def __init__(self) -> None:
        self.disconnected: list[str] = []

    async def get_connection(self, connection_id):
        return SimpleNamespace(id=connection_id, client_id="client_a")

    def instagram_core_channel_binding(self, connection_id):
        return {"bindingId": "binding_1"}

    def disconnect_instagram_connection(self, connection_id):
        self.disconnected.append(connection_id)
        return SimpleNamespace(public_dict=lambda: {"id": connection_id, "status": "disconnected"})


def _run(monkeypatch, core_status: int, service: _Service) -> None:
    class _Core:
        async def revoke_binding(self, **_kwargs):
            raise CoreControlPlaneError("Core refused", status_code=core_status)

    monkeypatch.setattr(router, "_service", service)
    monkeypatch.setattr(router, "get_core_control_plane_client", lambda: _Core())
    monkeypatch.setattr(router, "_authenticated_actor_id", lambda _request: "operator")
    monkeypatch.setattr(router, "require_reviewer_connection_access", lambda *_args: None)
    asyncio.run(router.disconnect_instagram("conn_1", SimpleNamespace()))


@pytest.mark.parametrize("core_status", [403, 404])
def test_disconnects_locally_when_core_no_longer_has_the_tenant_or_binding(monkeypatch, core_status):
    service = _Service()
    _run(monkeypatch, core_status, service)

    assert service.disconnected == ["conn_1"]


@pytest.mark.parametrize("core_status", [401, 502, 503, 504])
def test_other_core_failures_still_stop_the_disconnect(monkeypatch, core_status):
    service = _Service()
    with pytest.raises(HTTPException):
        _run(monkeypatch, core_status, service)
    assert service.disconnected == []
