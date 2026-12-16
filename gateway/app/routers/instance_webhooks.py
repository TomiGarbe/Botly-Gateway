import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from app.core.instance_names import validate_instance_name
from app.core.logging import get_logger
from app.core.secret_protection import SecretRedactor
from app.models.requests import WebhookConfigRequest, WebhookEnabledRequest
from app.services.audit import audit_event
from app.services.core_binding_guard import bind_on_core_sync, release_on_core_sync, require_bound_channel, same_channel
from app.services.instance_webhooks import (
    build_auth_headers,
    create_webhook,
    delete_webhook,
    get_dispatch_metrics,
    get_webhook,
    list_instance_webhooks,
    list_recent_dispatches,
    list_webhook_dispatches,
    mask_headers_for_log,
    set_webhook_enabled,
    set_webhook_filters,
    update_webhook,
)
from app.services.webhook_delivery import dispatch_webhook_with_retry
from app.services.webhook_delivery import diagnose_webhook_target

logger = get_logger(__name__)
# Compatibility API used by the existing connection screen. New callers should
# use the connection-owned /webhooks contract, which does not trust a supplied
# instance name for ownership.
router = APIRouter(prefix="/instances/{instance_name}/webhooks", tags=["instance-webhooks"], deprecated=True)


# [a-z0-9_]+ ASCII only: the same rule as every {instance_name} route (app.core.instance_names).
_validate_instance_name = validate_instance_name


def _validate_url(url: str) -> str:
    value = str(url or "").strip()
    if not value.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="URL invalida: debe iniciar con http:// o https://")
    return value


def _check_instance_scope(request: Request, instance_name: str) -> None:
    auth_instance = getattr(request.state, "auth_instance", None)
    if auth_instance and auth_instance != instance_name:
        raise HTTPException(status_code=403, detail="Token no autorizado para esta instancia")


# Core marks the webhook of each of its channels with this header. Core calls with one
# global key and does not say which business asks, so the mark is what keeps one
# channel from taking over or turning off the webhook of another on the same instance.
_CHANNEL_HEADER = "x-botly-channel-id"
# Never a channel id: a webhook carrying two different marks matches no request.
_AMBIGUOUS_OWNER = "\x00ambiguous"


def _channel_marks(custom_headers: Any) -> set[str]:
    if not isinstance(custom_headers, dict):
        return set()
    return {
        str(value or "").strip()
        for key, value in custom_headers.items()
        if str(key).strip().lower() == _CHANNEL_HEADER and str(value or "").strip()
    }


def _channel_owner(custom_headers: Any) -> str:
    """The channel a webhook (or a request) carries; whatever the header's case, an empty duplicate never hides it."""
    marks = _channel_marks(custom_headers)
    if len(marks) > 1:
        # Two spellings with different channels: claims no single owner, so it matches none.
        return _AMBIGUOUS_OWNER
    return next(iter(marks), "")


def _require_channel_owner(instance_name: str, *, claimed: str, webhook_id: str | None = None) -> None:
    """409 when a webhook already marked for another channel would be created beside or overwritten.

    ``webhook_id`` None checks every webhook of the instance (create); otherwise only that one (update).
    """
    if claimed == _AMBIGUOUS_OWNER:
        raise HTTPException(status_code=400, detail="X-Botly-Channel-Id repetido con valores distintos")
    for item in list_instance_webhooks(instance_name, reveal_secrets=True):
        if webhook_id is not None and str(item.get("id") or "") != webhook_id:
            continue
        owner = _channel_owner(item.get("customHeaders"))
        if owner and owner != claimed:
            logger.warning("webhook_owner_conflict", instance=instance_name, webhook_id=item.get("id"))
            audit_event("instance_webhook_owner_conflict", instance=instance_name, webhookId=item.get("id"))
            raise HTTPException(status_code=409, detail="La instancia ya tiene un webhook de otro canal")


def _require_bound_webhook_owner(
    request: Request, instance_name: str, *, claimed: str, action: str, own: str = ""
) -> None:
    """On a connection bound to a Core channel, Core may only save a webhook of that channel.

    ``own`` is the channel whose webhook is being turned off: it may still do that (Core turns a
    webhook off with PUT), so a channel never gets stuck with a webhook it cannot stop.
    """
    bound = require_bound_channel(request, instance_name, action=action, also_allowed=own)
    if bound and not same_channel(claimed, bound) and not same_channel(claimed, own):
        logger.warning("core_binding_mismatch", instance=instance_name, action=action, requested_channel=claimed or None)
        audit_event("core_binding_mismatch", instance=instance_name, action=action, requestedChannel=claimed or None)
        raise HTTPException(status_code=409, detail="La conexión pertenece a otro canal de Core")


def _bind_or_refuse(request: Request, instance_name: str, webhook_id: str, *, claimed: str, created: bool) -> None:
    """Bind the number to the channel whose webhook was just turned on (core_binding_guard).

    If another channel got the number first, the webhook just saved is undone (removed when this
    request created it, turned off otherwise) and Core gets the same 409 the guard gives.
    """
    if bind_on_core_sync(request, instance_name, claimed=claimed) != "conflict":
        return
    try:
        if created:
            delete_webhook(instance_name, webhook_id)
        else:
            set_webhook_enabled(instance_name, webhook_id, enabled=False)
    except Exception as error:
        logger.warning("core_binding_conflict_undo_failed", instance=instance_name, webhook_id=webhook_id, error=type(error).__name__)
    raise HTTPException(status_code=409, detail="La conexión pertenece a otro canal de Core")


def _webhook_mark(instance_name: str, webhook_id: str) -> str:
    for item in list_instance_webhooks(instance_name, reveal_secrets=True):
        if str(item.get("id") or "") == webhook_id:
            owner = _channel_owner(item.get("customHeaders"))
            return "" if owner == _AMBIGUOUS_OWNER else owner
    return ""


@router.get("")
@router.get("/", include_in_schema=False)
async def list_webhooks(instance_name: str, request: Request):
    name = _validate_instance_name(instance_name)
    _check_instance_scope(request, name)
    return {"items": list_instance_webhooks(name, reveal_secrets=False)}


@router.post("")
@router.post("/", include_in_schema=False)
async def create_webhook_route(instance_name: str, request: Request, body: WebhookConfigRequest):
    name = _validate_instance_name(instance_name)
    _check_instance_scope(request, name)
    claimed = _channel_owner(body.customHeaders)
    _require_bound_webhook_owner(request, name, claimed=claimed, action="webhook_create")
    _require_channel_owner(name, claimed=claimed)
    item = create_webhook(
        name,
        name=body.name,
        url=_validate_url(body.url),
        enabled=body.enabled,
        auth_type=body.authType,
        auth_config=body.authConfig,
        custom_headers=body.customHeaders,
        event_filters=body.eventFilters,
    )
    if body.enabled:
        _bind_or_refuse(request, name, item["id"], claimed=claimed, created=True)
    logger.info("webhook_create", instance=name, webhook_id=item["id"], auth_type=item["authType"])
    audit_event(
        "instance_webhook_created",
        instance=name,
        webhookId=item["id"],
        authType=item["authType"],
        enabled=item["enabled"],
    )
    return item


@router.put("/{webhook_id}")
async def update_webhook_route(instance_name: str, webhook_id: str, request: Request, body: WebhookConfigRequest):
    name = _validate_instance_name(instance_name)
    _check_instance_scope(request, name)
    # customHeaders replaces the stored ones: a request without the mark would erase it.
    claimed = _channel_owner(body.customHeaders)
    stored = "" if body.enabled else _webhook_mark(name, webhook_id)
    own = stored if same_channel(claimed, stored) else ""
    _require_bound_webhook_owner(request, name, claimed=claimed, action="webhook_update", own=own)
    _require_channel_owner(name, claimed=claimed, webhook_id=webhook_id)
    item = update_webhook(
        name,
        webhook_id,
        name=body.name,
        url=_validate_url(body.url),
        enabled=body.enabled,
        auth_type=body.authType,
        auth_config=body.authConfig,
        custom_headers=body.customHeaders,
        event_filters=body.eventFilters,
    )
    if not item:
        raise HTTPException(status_code=404, detail="Webhook no encontrado")
    if body.enabled:
        _bind_or_refuse(request, name, webhook_id, claimed=claimed, created=False)
    logger.info("webhook_update", instance=name, webhook_id=webhook_id, auth_type=item["authType"], enabled=item["enabled"])
    audit_event(
        "instance_webhook_updated",
        instance=name,
        webhookId=webhook_id,
        authType=item["authType"],
        enabled=item["enabled"],
    )
    return item


@router.patch("/{webhook_id}/enabled")
async def set_enabled_route(instance_name: str, webhook_id: str, request: Request, body: WebhookEnabledRequest):
    name = _validate_instance_name(instance_name)
    _check_instance_scope(request, name)
    # Turning off a webhook of one's own channel is always allowed; turning one on, only the bound channel.
    own = "" if body.enabled else _webhook_mark(name, webhook_id)
    require_bound_channel(request, name, action="webhook_enabled", also_allowed=own)
    item = set_webhook_enabled(name, webhook_id, enabled=body.enabled)
    if not item:
        raise HTTPException(status_code=404, detail="Webhook no encontrado")
    if body.enabled:
        _bind_or_refuse(request, name, webhook_id, claimed=_webhook_mark(name, webhook_id), created=False)
    audit_event("instance_webhook_enabled_changed", instance=name, webhookId=webhook_id, enabled=item["enabled"])
    return item


@router.patch("/{webhook_id}/filters")
async def set_filters_route(instance_name: str, webhook_id: str, request: Request, body: dict[str, bool]):
    name = _validate_instance_name(instance_name)
    _check_instance_scope(request, name)
    require_bound_channel(request, name, action="webhook_filters")
    item = set_webhook_filters(name, webhook_id, body)
    if not item:
        raise HTTPException(status_code=404, detail="Webhook no encontrado")
    audit_event("instance_webhook_filters_updated", instance=name, webhookId=webhook_id)
    return item


@router.delete("/{webhook_id}")
async def delete_webhook_route(instance_name: str, webhook_id: str, request: Request):
    name = _validate_instance_name(instance_name)
    _check_instance_scope(request, name)
    # A channel may always remove its own webhook, even from a connection bound to another one.
    mark = _webhook_mark(name, webhook_id)
    require_bound_channel(request, name, action="webhook_delete", also_allowed=mark)
    ok = delete_webhook(name, webhook_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Webhook no encontrado")
    # The channel's last webhook on this number is gone: the binding that its sync made goes too.
    release_on_core_sync(request, name, channel_id=mark)
    logger.info("webhook_delete", instance=name, webhook_id=webhook_id)
    audit_event("instance_webhook_deleted", instance=name, webhookId=webhook_id)
    return {"ok": True}


@router.post("/{webhook_id}/test")
async def test_webhook_route(instance_name: str, webhook_id: str, request: Request):
    name = _validate_instance_name(instance_name)
    logger.info("[WEBHOOK_TEST][START] webhook test requested", instance=name, webhook_id=webhook_id)
    _check_instance_scope(request, name)

    try:
        item = get_webhook(name, webhook_id, reveal_secrets=True)
        logger.info(
            "[WEBHOOK_TEST][LOAD] webhook loaded",
            instance=name,
            webhook_id=webhook_id,
            found=bool(item),
        )
        if not item:
            raise HTTPException(status_code=404, detail="Webhook no encontrado")
        if not item.get("enabled"):
            raise HTTPException(status_code=400, detail="Webhook deshabilitado")

        logger.info(
            "[WEBHOOK_TEST][AUTH] webhook auth metadata",
            instance=name,
            webhook_id=webhook_id,
            auth_type=item.get("authType"),
            has_auth_config=bool(item.get("authConfig")),
            has_custom_headers=bool(item.get("customHeaders")),
        )

        url = _validate_url(str(item.get("url") or ""))
        payload: dict[str, Any] = {
            "id": "test_webhook",
            "event": "TEST_WEBHOOK",
            "instance": name,
            "timestamp": int(time.time() * 1000),
            "layer": "business",
            "type": "message",
            "messageType": "text",
            "sender": "test@botly",
            "recipient": name,
            "text": "test webhook",
            "content": "test webhook",
            "status": "received",
            "message": {"id": "test-msg", "kind": "text", "from": "test@botly", "text": "test webhook"},
            "meta": {"source": "manual_test"},
            "category": "business_message",
        }
        logger.info(
            "[WEBHOOK_TEST][PAYLOAD] payload ready",
            instance=name,
            webhook_id=webhook_id,
            url=SecretRedactor.redact_url(url),
            payload_event=payload.get("event"),
            payload_type=payload.get("type"),
        )

        logger.info("[WEBHOOK_TEST][SEND] dispatch start", instance=name, webhook_id=webhook_id, url=SecretRedactor.redact_url(url))
        result = await dispatch_webhook_with_retry(
            payload=payload,
            request_id=f"test-{webhook_id[:6]}",
            item=item,
            test_mode=True,
        )
        logger.info(
            "[WEBHOOK_TEST][RESPONSE] dispatch finished",
            instance=name,
            webhook_id=webhook_id,
            ok=bool(result.get("ok")),
            status_code=result.get("statusCode"),
            status=result.get("status"),
            retries_used=result.get("retriesUsed"),
            latency_ms=result.get("latencyMs"),
        )
        return {
            "ok": bool(result.get("ok")),
            "status": int(result.get("statusCode") or 0),
            "error": result.get("error"),
            "retriesUsed": int(result.get("retriesUsed") or 0),
            "latencyMs": float(result.get("latencyMs") or 0.0),
            "dispatchStatus": result.get("status"),
            "request": {
                "payload": payload,
                "headers": {
                    "authType": item.get("authType"),
                    "masked": mask_headers_for_log({"Content-Type": "application/json", **build_auth_headers(item)}),
                },
                "url": SecretRedactor.redact_url(url),
            },
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(
            "[WEBHOOK_TEST][ERROR] unhandled exception during webhook test",
            instance=name,
            webhook_id=webhook_id,
            error=SecretRedactor.redact_url(str(exc)),
        )
        raise HTTPException(
            status_code=500,
            detail={
                "code": "WEBHOOK_TEST_INTERNAL_ERROR",
                "message": "Fallo interno ejecutando test de webhook",
                "error": SecretRedactor.redact_url(str(exc)),
            },
        ) from exc


@router.get("/{webhook_id}/dispatches")
async def list_dispatches_route(instance_name: str, webhook_id: str, request: Request, limit: int = 20):
    name = _validate_instance_name(instance_name)
    _check_instance_scope(request, name)
    item = get_webhook(name, webhook_id, reveal_secrets=False)
    if not item:
        raise HTTPException(status_code=404, detail="Webhook no encontrado")
    safe_limit = max(1, min(limit, 100))
    return {"items": list_webhook_dispatches(name, webhook_id, limit=safe_limit)}


@router.get("/deliveries")
async def list_recent_deliveries_route(instance_name: str, request: Request, limit: int = 50, outcome: str = "all"):
    name = _validate_instance_name(instance_name)
    _check_instance_scope(request, name)
    safe_limit = max(1, min(limit, 200))
    normalized_outcome = str(outcome or "all").strip().lower()
    success_filter: bool | None
    if normalized_outcome == "success":
        success_filter = True
    elif normalized_outcome == "failed":
        success_filter = False
    else:
        success_filter = None
    return {
        "items": list_recent_dispatches(name, limit=safe_limit, success=success_filter),
        "metrics": get_dispatch_metrics(name),
    }


@router.post("/{webhook_id}/diagnose")
async def diagnose_webhook_route(instance_name: str, webhook_id: str, request: Request):
    name = _validate_instance_name(instance_name)
    _check_instance_scope(request, name)
    item = get_webhook(name, webhook_id, reveal_secrets=True)
    if not item:
        raise HTTPException(status_code=404, detail="Webhook no encontrado")
    url = _validate_url(str(item.get("url") or ""))
    logger.info("webhook_network_diagnose_start", instance=name, webhook_id=webhook_id, url=SecretRedactor.redact_url(url))
    result = await diagnose_webhook_target(url=url, timeout_s=8.0)
    logger.info(
        "webhook_network_diagnose_result",
        instance=name,
        webhook_id=webhook_id,
        dns_ok=result.get("dns", {}).get("resolved"),
        tcp_ok=result.get("tcp", {}).get("ok"),
        http_ok=result.get("http", {}).get("ok"),
        http_status=result.get("http", {}).get("statusCode"),
    )
    return result
