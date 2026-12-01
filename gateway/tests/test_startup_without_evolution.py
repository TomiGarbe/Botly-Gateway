"""El arranque no depende de Evolution: una celda sólo con canales oficiales lo tiene apagado."""

import asyncio

import pytest

import app.main as main
from app.adapters.evolution.errors import EvolutionError


class _Service:
    def __init__(self, outcome):
        self._outcome = outcome

    async def migrate_legacy_connections(self) -> int:
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


def test_migration_is_skipped_when_evolution_is_unreachable(monkeypatch) -> None:
    error = EvolutionError("Botly Gateway transport error on GET /instance/fetchInstances: All connection attempts failed")
    monkeypatch.setattr(main, "_connection_service", _Service(error))

    assert asyncio.run(main._migrate_legacy_connections()) is None


def test_migration_result_is_returned_when_evolution_answers(monkeypatch) -> None:
    monkeypatch.setattr(main, "_connection_service", _Service(2))

    assert asyncio.run(main._migrate_legacy_connections()) == 2


def test_other_migration_failures_still_stop_the_startup(monkeypatch) -> None:
    monkeypatch.setattr(main, "_connection_service", _Service(OSError("registry not writable")))

    with pytest.raises(OSError):
        asyncio.run(main._migrate_legacy_connections())
