"""One WhatsApp Business Account (WABA) belongs to one Botly client.

Templates and their webhooks are WABA-wide, so a WABA linked to connections of
two clients would let each one see and delete the other's templates.  New links
to a WABA another client already uses are rejected; connections that were
already in that state get no template operations or events until fixed.
A client may link several numbers of the same WABA.
"""
from __future__ import annotations

from typing import Any

from app.services.audit import audit_event
from app.services.connection_registry import get_connection_registry
from app.services.credential_manager import get_credential_manager

WABA_ALREADY_LINKED = "waba_already_linked"
WABA_SHARED_ACROSS_CLIENTS = "waba_shared_across_clients"
_LINKED_MESSAGE = "Esta cuenta de WhatsApp Business ya está vinculada a otro cliente de Botly."


class WabaAlreadyLinkedError(Exception):
    status_code = 409
    code = WABA_ALREADY_LINKED

    def __init__(self) -> None:
        # Never names the other client or its connection.
        super().__init__(_LINKED_MESSAGE)

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": str(self)}


def _legacy_client_id() -> str:
    from app.services.connections import _MIGRATION_CLIENT_ID

    return _MIGRATION_CLIENT_ID


def client_for_instance(instance_name: str, *, default: str | None = None) -> str:
    """The client of a Gateway instance; legacy instances without a record join the migration client."""
    record = get_connection_registry().connection_record(instance_name)
    client_id = str(record.get("client_id") or "") if isinstance(record, dict) else ""
    return client_id or default or _legacy_client_id()


def waba_connections(waba_id: str) -> dict[str, str]:
    """Live Meta WhatsApp connections on the WABA: {instance: client_id}.

    Credentials of a deleted connection are ignored.  Credentials of a legacy
    instance that never got a registry record still hold the WABA, for the
    migration client.  Legacy rows carry no provider, so every live row with
    official credentials counts: only Meta Cloud connections have them.
    """
    registry = get_connection_registry()
    linked: dict[str, str] = {}
    for name in get_credential_manager().find_instances_by_business_account_id(waba_id):
        record = registry.connection_record(name)
        if record is None:
            if not registry.is_deleted_legacy_name(name):
                linked[name] = _legacy_client_id()
            continue
        if not isinstance(record, dict):
            continue
        linked[name] = str(record.get("client_id") or "") or _legacy_client_id()
    return linked


_ACTIVE_SETUP_STATES = {"onboarding", "provisioning"}


def _setup_clients(waba_id: str, *, exclude_instance: str) -> set[str]:
    """Clients with a Meta setup in progress that already declared this WABA (credentials may exist before the connection)."""
    clients = set()
    for setup in get_connection_registry().setup_records():
        if setup.get("provider_id") != "meta" or setup.get("state") not in _ACTIVE_SETUP_STATES:
            continue
        if str(setup.get("runtime_name") or "") == exclude_instance:
            continue
        resources = setup.get("external_resources") if isinstance(setup.get("external_resources"), list) else []
        if any(isinstance(item, dict) and item.get("kind") == "meta_business_account"
               and str(item.get("identifier") or "").strip() == waba_id for item in resources):
            clients.add(str(setup.get("client_id") or ""))
    return clients


def ensure_waba_available(waba_id: str, *, client_id: str, instance_name: str) -> None:
    """Reject linking ``instance_name`` (of ``client_id``) to a WABA another client already uses."""
    target = str(waba_id or "").strip()
    if not target:
        return
    others = {client for name, client in waba_connections(target).items() if name != instance_name}
    others |= _setup_clients(target, exclude_instance=instance_name)
    if others - {client_id}:
        audit_event("meta_waba_link_rejected", wabaId=target, instance=instance_name)
        raise WabaAlreadyLinkedError()


_AUDITED_SHARED_WABAS: set[str] = set()


def waba_is_shared_across_clients(waba_id: str, *, connections: dict[str, str] | None = None) -> bool:
    linked = connections if connections is not None else waba_connections(waba_id)
    if len(set(linked.values())) <= 1:
        return False
    # Once per WABA and process: template reads and webhooks must not flood the audit log.
    if waba_id not in _AUDITED_SHARED_WABAS:
        _AUDITED_SHARED_WABAS.add(waba_id)
        audit_event("meta_template_waba_shared_by_clients", wabaId=waba_id, clients=len(set(linked.values())))
    return True
