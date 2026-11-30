"""Instances another environment is allowed to send through (the DEV exception for Botly).

``RESTRICTED_INSTANCES`` names Gateway instances whose key is held outside production. For them:
the instance key only reaches ``POST /v1/outbound/messages``, and every canonical send, with any
credential, is plain text to a number in ``RESTRICTED_INSTANCE_RECIPIENTS``. Nothing else leaves
(no media URL the Gateway would download inside its own network, no quote, no group).
An empty recipient list allows nobody. Delete this module and the two settings with the exception.
"""
from __future__ import annotations

from app.core.config import get_settings
from app.core.logging import get_logger
from app.services.instance_auth import get_instance_key_info

logger = get_logger(__name__)

ALLOWED_INSTANCE_KEY_PATH = "/v1/outbound/messages"


def _csv(value: object) -> frozenset[str]:
    return frozenset(item.strip() for item in str(value or "").split(",") if item.strip())


def is_restricted(instance_name: str | None) -> bool:
    return str(instance_name or "").strip() in _csv(getattr(get_settings(), "restricted_instances", ""))


def report() -> None:
    """Say at startup what is restricted: a wrong name restricts nothing, so it must be visible."""
    for name in sorted(_csv(getattr(get_settings(), "restricted_instances", ""))):
        if get_instance_key_info(name).get("hasApiKey"):
            logger.warning("restricted_instance_active", instance=name, recipients=len(allowed_recipients()))
        else:
            logger.error("restricted_instance_unknown_name", instance=name,
                         detail="No instance key with this name: nothing is restricted by it.")


def allowed_recipients() -> frozenset[str]:
    return _csv(getattr(get_settings(), "restricted_instance_recipients", ""))


def refusal(message: object, recipient: str) -> str | None:
    """Why a send through a restricted instance is refused, or None. ``recipient`` is what would be sent to."""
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
    number, _, domain = str(recipient or "").partition("@")
    if domain not in {"", "s.whatsapp.net"} or number not in allowed_recipients():
        return "recipient"
    return None
