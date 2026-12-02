"""Los workers piden las instancias al proveedor sólo cuando tienen trabajo.

En una celda sin Evolution, pedirlas en cada tick deja un error por segundo en el log.
"""

import asyncio

import pytest

from app.services import automations, operations


class _Supplier:
    def __init__(self, instances=None):
        self.calls = 0
        self._instances = instances or []

    async def __call__(self):
        self.calls += 1
        return list(self._instances)


def test_operation_worker_does_not_fetch_instances_without_a_job(tmp_path, monkeypatch):
    monkeypatch.setattr(operations, "_path", lambda: tmp_path / "operations.json")
    supplier = _Supplier()

    assert asyncio.run(operations.run_next_job(worker_id="w1", instance_supplier=supplier)) is None
    assert supplier.calls == 0


def test_operation_worker_fetches_instances_once_for_a_claimed_job(tmp_path, monkeypatch):
    monkeypatch.setattr(operations, "_path", lambda: tmp_path / "operations.json")
    job = operations.create_job(operation_type="reconnect", targets=["one", "two"])
    supplier = _Supplier()

    finished = asyncio.run(operations.run_next_job(worker_id="w1", instance_supplier=supplier))

    assert supplier.calls == 1
    assert finished and finished["id"] == job["id"]
    assert finished["status"] == "error"  # sin instancias, los targets ya no están disponibles


def test_failed_instance_fetch_returns_the_job_to_pending(tmp_path, monkeypatch):
    monkeypatch.setattr(operations, "_path", lambda: tmp_path / "operations.json")
    job = operations.create_job(operation_type="reconnect", targets=["one"])

    async def unavailable():
        raise RuntimeError("Evolution unavailable")

    with pytest.raises(RuntimeError):
        asyncio.run(operations.run_next_job(worker_id="w1", instance_supplier=unavailable))

    stored = operations.get_job(job["id"])
    assert stored["status"] == "pending"
    assert stored["workerId"] is None and stored["leaseExpiresAt"] is None
    # El próximo tick lo toma enseguida, sin esperar al lease.
    finished = asyncio.run(operations.run_next_job(worker_id="w2", instance_supplier=_Supplier()))
    assert finished and finished["id"] == job["id"] and finished["status"] == "error"


def test_idle_worker_writes_its_heartbeat_every_30_seconds_not_every_tick(tmp_path, monkeypatch):
    monkeypatch.setattr(operations, "_path", lambda: tmp_path / "operations.json")
    clock = [1_000_000]
    monkeypatch.setattr(operations, "_now", lambda: clock[0])
    writes = []
    real_write = operations._write_unlocked
    monkeypatch.setattr(operations, "_write_unlocked", lambda store: (writes.append(clock[0]), real_write(store)))

    for _ in range(5):
        assert operations._claim_next("w1") is None
        clock[0] += 1_000
    clock[0] = 1_000_000 + 30_000
    assert operations._claim_next("w1") is None

    assert writes == [1_000_000, 1_030_000]
    assert operations.worker_summary()[0]["status"] == "online"


def test_scheduler_does_not_fetch_instances_without_due_automations(monkeypatch):
    monkeypatch.setattr(automations, "list_automations", lambda **_kwargs: [
        {"id": "later", "trigger": {"type": "schedule"}, "nextExecutionAt": 10**15},
        {"id": "event", "trigger": {"type": "webhook"}, "nextExecutionAt": 0},
    ])
    supplier = _Supplier()

    assert asyncio.run(automations.run_due_automations(instance_supplier=supplier)) == []
    assert supplier.calls == 0


def test_scheduler_fetches_instances_once_for_several_due_automations(monkeypatch):
    monkeypatch.setattr(automations, "list_automations", lambda **_kwargs: [
        {"id": "a", "trigger": {"type": "schedule"}, "nextExecutionAt": 0},
        {"id": "b", "trigger": {"type": "schedule"}, "nextExecutionAt": 0},
    ])
    seen = []

    async def execute(automation_id, *, instances, trigger, **_kwargs):
        seen.append((automation_id, instances, trigger))
        return {"id": automation_id}

    monkeypatch.setattr(automations, "execute_automation", execute)
    supplier = _Supplier([{"name": "runtime-a"}])

    executed = asyncio.run(automations.run_due_automations(instance_supplier=supplier))

    assert [item["id"] for item in executed] == ["a", "b"]
    assert supplier.calls == 1
    assert all(item[1] == [{"name": "runtime-a"}] and item[2] == "scheduler" for item in seen)
