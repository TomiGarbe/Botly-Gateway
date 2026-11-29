"""Official API: why a delivery failed, and which message a reply quotes, reach Core."""

from app.routers.meta_webhook import _message_data, _status_errors
from app.services import normalization


def test_a_failed_status_carries_metas_reason_without_message_content() -> None:
    item = {
        "id": "wamid.1", "status": "failed", "recipient_id": "5493510000000",
        "errors": [{"code": 131047, "title": "Re-engagement message", "message": "Re-engagement message",
                    "error_data": {"details": "Message failed to send because more than 24 hours have passed"}}],
    }
    errors = _status_errors(item)
    assert errors == [{"code": 131047, "title": "Re-engagement message",
                       "details": "Message failed to send because more than 24 hours have passed"}]

    event = normalization.normalize_webhook({
        "event": "MESSAGES_UPDATE", "instance": "runtime-meta", "provider": "meta",
        "data": {"key": {"id": "wamid.1", "remoteJid": "5493510000000", "fromMe": True}, "status": "failed", "errors": errors},
    })
    assert event["status"] == "failed"
    assert event["metadata"]["errors"][0]["code"] == 131047


def test_a_delivered_status_has_no_errors() -> None:
    event = normalization.normalize_webhook({
        "event": "MESSAGES_UPDATE", "instance": "runtime-meta", "provider": "meta",
        "data": {"key": {"id": "wamid.2", "remoteJid": "5493510000000", "fromMe": True}, "status": "delivered", "errors": []},
    })
    assert "errors" not in event["metadata"]
    assert _status_errors({"errors": "nope"}) == []


def test_a_cloud_reply_quotes_the_message_like_evolution() -> None:
    message = {
        "from": "5493510000000", "id": "wamid.reply", "timestamp": "1795925881", "type": "text",
        "text": {"body": "Sí, a las 10"}, "context": {"from": "5493519999999", "id": "wamid.original"},
    }
    data = _message_data(message, [])
    assert data["contextInfo"] == {"stanzaId": "wamid.original", "participant": "5493519999999@s.whatsapp.net"}

    event = normalization.normalize_webhook({"event": "MESSAGES_UPSERT", "instance": "runtime-meta", "provider": "meta", "data": data})
    assert event["context"]["quoted"]["messageId"] == "wamid.original"


def test_a_message_without_context_quotes_nothing() -> None:
    data = _message_data({"from": "5493510000000", "id": "wamid.x", "type": "text", "text": {"body": "Hola"}}, [])
    assert "contextInfo" not in data


def test_an_evolution_error_status_is_a_failure() -> None:
    event = normalization.normalize_webhook({
        "event": "messages.update", "instance": "runtime-evo",
        "data": {"key": {"id": "3EB0X", "remoteJid": "5493510000000@s.whatsapp.net", "fromMe": True}, "status": "ERROR"},
    })
    assert event["status"] == "failed"
