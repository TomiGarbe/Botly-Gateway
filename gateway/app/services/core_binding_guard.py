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
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request

from app.core.logging import get_logger
from app.services.audit import audit_event
from app.services.connection_registry import get_connection_registry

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
