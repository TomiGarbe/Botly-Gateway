"""Meta template webhooks -> Core events (whatsapp-templates-v1 section 6).

``message_template_status_update`` and ``template_category_update`` carry the
WABA id but no phone number, so the event goes to every channel on that WABA,
through the same per-instance webhooks that deliver messages to Core.
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from app.services.whatsapp_templates import TEMPLATE_CATEGORIES, TEMPLATE_STATUSES

TEMPLATE_WEBHOOK_FIELDS = frozenset({"message_template_status_update", "template_category_update"})


def _text(value: Any, limit: int = 512) -> str | None:
    text = str(value or "").strip()
    return text[:limit] or None


def _category(value: Any) -> str | None:
    return TEMPLATE_CATEGORIES.get(str(value or "").strip().upper())


def template_event_body(field: str, value: dict[str, Any]) -> tuple[str, str, dict[str, Any], str] | None:
    """(subtype, eventType, template, dedupe value) for a template change, or None if unusable."""
    template_id = _text(value.get("message_template_id"), 64)
    if template_id is None:
        return None
    base = {
        "id": template_id,
        "name": _text(value.get("message_template_name")),
        "language": _text(value.get("message_template_language"), 16),
    }
    if field == "message_template_status_update":
        raw_status = str(value.get("event") or "").strip().upper()
        reason = _text(value.get("reason"))
        other = value.get("other_info") if isinstance(value.get("other_info"), dict) else None
        template = {
            **base,
            "status": TEMPLATE_STATUSES.get(raw_status, "unknown"),
            "reason": reason if reason and reason.upper() != "NONE" else None,
            "otherInfo": {"title": _text(other.get("title")), "description": _text(other.get("description"), 1024)} if other else None,
        }
        return "template_status", "whatsapp.template.status_updated", template, raw_status
    if field == "template_category_update":
        template = {
            **base,
            "previousCategory": _category(value.get("previous_category")),
            "newCategory": _category(value.get("new_category")),
        }
        return "template_category", "whatsapp.template.category_updated", template, str(value.get("new_category") or "")
    return None


def template_events_for_instances(
    *, field: str, value: dict[str, Any], waba_id: str, entry_time: Any, instances: list[str],
) -> list[dict[str, Any]]:
    body = template_event_body(field, value)
    if body is None:
        return []
    subtype, event_type, template, dedupe_value = body
    event_id = "tpl_" + hashlib.sha256(json.dumps(
        [waba_id, field, template["id"], template["language"], dedupe_value, str(entry_time or "")],
        separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")).hexdigest()
    seconds = entry_time if isinstance(entry_time, int) and not isinstance(entry_time, bool) else None
    timestamp = seconds * 1000 if seconds else int(time.time() * 1000)
    return [
        {
            "id": event_id,
            "type": "event",
            "subtype": subtype,
            # Deliberate: a Core without template support discards it as a status event.
            "messageType": "status",
            "eventType": event_type,
            "category": "business_event",
            "instance": instance,
            "provider": "meta",
            "timestamp": timestamp,
            "template": dict(template),
        }
        for instance in instances
    ]
