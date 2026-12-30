"""A second, limited way into one instance for another environment (the DEV exception for Botly).

Production keeps using the instance and its key unchanged. On top of that:

* A DEV key, configured only as its SHA-256 (``RESTRICTED_KEY_SHA256``) and bound to
  ``RESTRICTED_KEY_INSTANCE``, reaches only ``POST /v1/outbound/messages``, and only sends plain
  text to a number in ``RESTRICTED_RECIPIENTS``. Nothing the Gateway would download, no quote,
  no group. The instance is bound to production's Core channel; this key sends from DEV's.
* A webhook to the DEV host (and to any host in ``RESTRICTED_WEBHOOK_HOSTS``) only receives, from that instance, the
  messages (and delivery statuses) of those numbers, without the provider's raw batch.

Everything fails closed: without numbers nothing is sent or forwarded. Delete this module and the
settings with the exception, after deleting the DEV webhook.
"""
from __future__ import annotations

import hashlib
import hmac
from typing import Any
from urllib.parse import urlsplit

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)

ALLOWED_KEY_PATH = "/v1/outbound/messages"
# Always filtered, with or without settings: a missing or mistyped variable must never open production
# traffic to the DEV host. RESTRICTED_WEBHOOK_HOSTS adds aliases.
DEV_WEBHOOK_HOSTS = frozenset({"dev.botly.com.ar"})
_WHATSAPP_DOMAINS = {"", "s.whatsapp.net"}


def _setting(name: str) -> str:
    return str(getattr(get_settings(), name, "") or "").strip()


def _csv(name: str) -> frozenset[str]:
    return frozenset(item.strip().lower() for item in _setting(name).split(",") if item.strip())


def allowed_recipients() -> frozenset[str]:
    return _csv("restricted_recipients")


def instance_for_key(provided_key: str) -> str | None:
    """The instance a restricted key may send through, or None when it is not that key."""
    expected, instance = _setting("restricted_key_sha256").lower(), _setting("restricted_key_instance")
    if not expected or not instance or not provided_key:
        return None
    digest = hashlib.sha256(provided_key.encode("utf-8")).hexdigest()
    return instance if hmac.compare_digest(digest.encode(), expected.encode("utf-8")) else None


def _allowed_number(value: object) -> bool:
    number, _, domain = str(value or "").partition("@")
    return domain in _WHATSAPP_DOMAINS and number in allowed_recipients()


def refusal(message: object, recipient: str) -> str | None:
    """Why a send with the restricted key is refused, or None. ``recipient`` is what would be sent to."""
    payload = message.message
    if (
        payload.kind != "text"
        or payload.attachments
        or payload.reply_to is not None
        or payload.reaction is not None
        or payload.location is not None
        or payload.contacts
        or getattr(getattr(message, "recipient", None), "type", None) == "group"
    ):
        return "message_kind"
    if not _allowed_number(recipient):
        return "recipient"
    return None


def idempotency_scope(key: str) -> str:
    """Keeps the restricted key's idempotency keys apart from production's."""
    return "r:" + hashlib.sha256(key.encode("utf-8")).hexdigest()


def is_restricted_webhook(url: str) -> bool:
    try:
        host = (urlsplit(str(url or "")).hostname or "").rstrip(".").lower()
    except ValueError:  # malformed: nothing can be sent to it either, so it stays as before
        return False
    return bool(host) and host in DEV_WEBHOOK_HOSTS | _csv("restricted_webhook_hosts")


def own_hooks(hooks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The connection's own webhooks. The extra one to the DEV host is never managed, counted or used by
    anything of production: not by the panel, not by groups."""
    return [hook for hook in hooks if not is_restricted_webhook(str(hook.get("url") or ""))]


def _without_raw_batches(value: Any) -> Any:
    # "metaCloud" is the whole provider POST: it can carry other people's messages.
    if isinstance(value, dict):
        return {key: _without_raw_batches(item) for key, item in value.items() if key not in {"metaCloud", "raw"}}
    if isinstance(value, list):
        return [_without_raw_batches(item) for item in value]
    return value


def payload_for_restricted_webhook(payload: dict[str, Any]) -> dict[str, Any] | None:
    """What a restricted webhook may receive from ``payload``, or None for nothing."""
    instance = _setting("restricted_key_instance")
    if not instance or str(payload.get("instance") or "") != instance:
        return None
    message = payload.get("message") if isinstance(payload.get("message"), dict) else {}
    context = payload.get("context") if isinstance(payload.get("context"), dict) else {}
    chat = context.get("chat") if isinstance(context.get("chat"), dict) else {}
    if chat.get("isGroup") or message.get("participant"):
        return None
    if payload.get("direction") == "inbound" and not message.get("fromMe"):
        allowed = _allowed_number(payload.get("sender")) and _allowed_number(message.get("from"))
        if chat.get("jid"):
            allowed = allowed and _allowed_number(chat.get("jid"))
    elif payload.get("subtype") == "message_status":
        allowed = _allowed_number(payload.get("recipient"))
    else:
        allowed = False
    return _without_raw_batches(payload) if allowed else None


def report() -> None:
    """Say at startup what the exception opens, and when it is half configured."""
    parts = {
        "key": bool(_setting("restricted_key_sha256")),
        "instance": _setting("restricted_key_instance"),
        "recipients": len(allowed_recipients()),
    }
    if not any(parts.values()):
        return
    if all(parts.values()):
        logger.warning("restricted_access_active", extra_hosts=sorted(_csv("restricted_webhook_hosts")), **parts)
    else:
        logger.error("restricted_access_incomplete", **parts)
