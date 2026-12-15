"""A connection bound to a Core channel answers, on Core's key, only to that channel.

Core calls the Gateway with one global key for every business. For webhooks, logout and key
revocation it names the channel it acts for in the ``X-Botly-Channel-Id`` request header. Core
can name a connection by its runtime name (``/instances/<name>``) even when another channel uses
it through ``/connections/<id>``. So when the connection has a ``core_channel`` binding, a call
on the global key that names no channel, or names another channel, is refused (409). This keeps
one business from adding its own webhook to another business's number, and keeps a deleted
business from logging out a number that now belongs to someone else.

Panel sessions (operators) are not limited by this guard, and neither are connections without a
binding.

A WhatsApp connection gets its binding the first time Core turns on a webhook on it for a channel
(owner's decision, 2026-12-15): from then on only that channel acts on the number. The binding moves
with the channel when Core turns its webhook off on one number and on on another, and goes away when
the channel removes its last webhook there (or logs out a number where it has none left). Bindings
made by Core's control-plane (Instagram, groups) are never moved or removed here. The Gateway runs
one process and these routes do not await between the guard and the binding; if another channel
still got the number first, the webhook just turned on goes off again and Core gets a 409.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException, Request

from app.core.logging import get_logger
from app.services.audit import audit_event
from app.services.connection_registry import CORE_SYNC_SOURCE, get_connection_registry
from app.services.instance_webhooks import list_instance_webhooks

logger = get_logger(__name__)

CHANNEL_HEADER = "x-botly-channel-id"


def same_channel(left: str, right: str) -> bool:
    """Channel ids are UUIDs: the same id may come in either case."""
    return bool(left) and left.strip().lower() == right.strip().lower()


def bound_channel_id(instance_name: str) -> str:
    """The Core channel the connection is bound to, or "" when it has no binding."""
    record = get_connection_registry().connection_record(instance_name)
    binding: Any = record.get("core_channel") if isinstance(record, dict) else None
    if not isinstance(binding, dict):
        return ""
    return str(binding.get("channelId") or "").strip()


def requested_channel_id(request: Request) -> str:
    """The channel the request names; "" when it names none or two different ones."""
    values = {str(value or "").strip() for value in request.headers.getlist(CHANNEL_HEADER)}
    values.discard("")
    return next(iter(values)) if len(values) == 1 else ""


def acts_for_core(request: Request) -> bool:
    """Only the global key is Core acting for a business; panel sessions are operators."""
    return getattr(request.state, "auth_method", None) == "gateway_api_key"


def require_bound_channel(request: Request, instance_name: str, *, action: str, also_allowed: str = "") -> str:
    """409 unless the request acts for the channel the connection is bound to.

    ``also_allowed`` names one more channel that may act (a webhook's own channel, to remove it).
    Returns the bound channel ("" when the guard does not apply).
    """
    if not acts_for_core(request):
        return ""
    bound = bound_channel_id(instance_name)
    if not bound:
        return ""
    requested = requested_channel_id(request)
    if same_channel(requested, bound) or same_channel(requested, also_allowed):
        return bound
    # The channel ids are not secrets: they say who tried what, for the audit.
    logger.warning(
        "core_binding_mismatch", instance=instance_name, action=action, requested_channel=requested or None
    )
    audit_event("core_binding_mismatch", instance=instance_name, action=action, requestedChannel=requested or None)
    raise HTTPException(status_code=409, detail="La conexión pertenece a otro canal de Core")


def _marked_for(item: dict[str, Any], channel_id: str) -> bool:
    headers = item.get("customHeaders")
    if not isinstance(headers, dict):
        return False
    return any(
        str(key).strip().lower() == CHANNEL_HEADER and same_channel(str(value or ""), channel_id)
        for key, value in headers.items()
    )


def _core_sync_channel(request: Request, claimed: str) -> str:
    """The channel Core syncs for: the header and the webhook's mark name the same one."""
    if not acts_for_core(request):
        return ""
    requested = requested_channel_id(request)
    return requested if same_channel(requested, claimed) else ""


def _left_the_number(legacy_name: str, channel_id: str) -> bool:
    """True when the channel has no webhook turned on in that number any more (unreadable: False)."""
    if not legacy_name:
        return False
    try:
        items = list_instance_webhooks(legacy_name, reveal_secrets=True)
    except Exception:
        return False
    return not any(item.get("enabled") and _marked_for(item, channel_id) for item in items)


def bind_on_core_sync(request: Request, instance_name: str, *, claimed: str) -> str:
    """After Core turned on a webhook of ``claimed``: bind the number to it if nothing is bound.

    Returns the registry's answer ("" when the request is not Core syncing a channel, "error" when
    the binding could not be written). "conflict" means another channel got the number first: the
    caller turns the webhook it just saved off and answers 409. Any other outcome leaves the sync
    as it was; why there is no binding goes to the log and the audit.
    """
    channel = _core_sync_channel(request, claimed)
    if not channel:
        return ""
    registry = get_connection_registry()
    try:
        # A number the channel left (its webhook there is off, or gone) gives the binding up.
        releasable = [
            str(record.get("id") or "")
            for record in registry.connection_records()
            if str(record.get("legacy_name") or "") != instance_name
            and isinstance(record.get("core_channel"), dict)
            and same_channel(str(record["core_channel"].get("channelId") or ""), channel)
            and _left_the_number(str(record.get("legacy_name") or ""), channel)
        ]
        outcome = registry.bind_core_channel_from_sync(
            instance_name,
            {"channelId": channel, "source": CORE_SYNC_SOURCE, "boundAt": datetime.now(timezone.utc).isoformat()},
            releasable_ids=releasable,
        )
    except Exception as error:  # the webhook is saved: a missing binding only leaves the old rules
        logger.warning("core_binding_sync_failed", instance=instance_name, error=type(error).__name__)
        return "error"
    holder = bound_channel_id(instance_name) if outcome == "already_bound" else ""
    if holder and not same_channel(holder, channel):
        # Only possible if another channel bound the number between the guard and here. A
        # core_channel without channelId (credentials, groups) binds no channel: left as it is.
        outcome = "conflict"
    if outcome == "bound":
        logger.info("core_binding_created", instance=instance_name, channel=channel)
        audit_event("core_binding_created", instance=instance_name, channel=channel, source=CORE_SYNC_SOURCE)
    elif outcome in {"channel_bound_elsewhere", "conflict"}:
        logger.warning("core_binding_skipped", instance=instance_name, channel=channel, reason=outcome)
        audit_event("core_binding_skipped", instance=instance_name, channel=channel, reason=outcome)
    elif outcome != "already_bound":
        logger.debug("core_binding_not_applicable", instance=instance_name, reason=outcome)
    return outcome


def release_on_core_sync(request: Request, instance_name: str, *, channel_id: str) -> bool:
    """After the bound channel removed a webhook or logged the number out: drop its binding.

    Only a binding this module made, only for the channel that acts, and only when no webhook of
    that channel is left on the number (Core removes the channel's webhook before the logout).
    """
    channel = _core_sync_channel(request, channel_id)
    if not channel:
        return False
    try:
        if any(_marked_for(item, channel) for item in list_instance_webhooks(instance_name, reveal_secrets=True)):
            return False
        released = get_connection_registry().release_core_sync_binding(instance_name, channel)
    except Exception as error:  # what was asked is done; a binding left behind only keeps the number guarded
        logger.warning("core_binding_release_failed", instance=instance_name, error=type(error).__name__)
        return False
    if released:
        logger.info("core_binding_released", instance=instance_name, channel=channel)
        audit_event("core_binding_released", instance=instance_name, channel=channel)
    return released
