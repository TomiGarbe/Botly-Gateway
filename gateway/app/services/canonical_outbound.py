"""Provider-neutral canonical outbound delivery owned by Botly Gateway."""
from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx

from app.connections import get_connection_manager
from app.core.logging import get_logger
from app.models.canonical_outbound import CanonicalOutboundMessage
from app.platforms.meta import MetaPlatformError
from app.providers.defaults import get_default_provider_registry
from app.providers.instagram import MetaInstagramProvider
from app.providers.registry import ProviderRegistry
from app.services.restricted_instances import idempotency_scope as restricted_scope, refusal
from app.services.connection_registry import ConnectionRegistry, get_connection_registry
from app.services.connections import (
    ConnectionNotFoundError,
    ConnectionService,
    UnsupportedConnectionProviderError,
    get_connection_service,
)
from app.services.whatsapp_templates import provider_error_fields, translate_send_error
from app.services.outbound_provider_attempts import (
    OutboundProviderAttemptStore,
    execute_outbound_attempt,
    get_outbound_provider_attempt_store,
)


logger = get_logger(__name__)

_EVOLUTION_WHATSAPP = ("evolution", "whatsapp")
_META_INSTAGRAM = ("meta", "instagram")
_META_WHATSAPP = ("meta", "whatsapp")
_MAX_OUTBOUND_MEDIA_BYTES = 16 * 1024 * 1024


def _provider_matches(*, connection_provider: str, channel_type: str, core_provider: str) -> bool:
    """Core models WhatsApp Cloud with the Evolution-shaped contract the Gateway emits for it."""
    if connection_provider == core_provider:
        return True
    return (connection_provider, channel_type) == _META_WHATSAPP and core_provider == "evolution"


class CanonicalOutboundError(Exception):
    def __init__(self, message: str, *, status_code: int, code: str, provider: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        # Meta's error identifiers (providerErrorCode...), whatsapp-templates-v1 section 1.
        self.provider = provider or {}

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": str(self), **self.provider}


@dataclass(frozen=True)
class ResolvedOutboundConnection:
    connection_id: str
    runtime_name: str
    provider: str
    channel_type: str


def resolve_channel_record(registry: ConnectionRegistry, *, channel_id: str, authenticated_instance: str | None,
                           restricted: bool = False) -> dict[str, Any]:
    """The Gateway connection of a Core channel: by the instance credential, or by a unique binding.

    ``restricted``: the DEV key (restricted_instances). Its Core has its own channel for the same
    number, so it never is the bound one, which is production's; what it sends is limited apart.
    """
    scoped_instance = str(authenticated_instance or "").strip()
    if scoped_instance:
        record = registry.connection_record(scoped_instance)
        if record is None:
            raise CanonicalOutboundError("Authenticated Gateway connection was not found.", status_code=404, code="connection_not_found")
        binding = record.get("core_channel") if isinstance(record.get("core_channel"), dict) else {}
        bound_channel_id = str(binding.get("channelId") or "").strip()
        if bound_channel_id and bound_channel_id != channel_id and not restricted:
            raise CanonicalOutboundError("Canonical channel does not match the authenticated connection.", status_code=409, code="channel_connection_mismatch")
        return record
    matches = [
        record for record in registry.connection_records()
        if isinstance(record.get("core_channel"), dict)
        and str(record["core_channel"].get("channelId") or "") == channel_id
    ]
    if len(matches) != 1:
        raise CanonicalOutboundError("Canonical channel is not uniquely bound to a Gateway connection.", status_code=409, code="channel_binding_missing")
    return matches[0]


class CanonicalOutboundService:
    def __init__(
        self,
        *,
        registry: ConnectionRegistry | None = None,
        connection_manager: Any | None = None,
        connection_service: ConnectionService | None = None,
        provider_registry: ProviderRegistry | None = None,
        attempt_store: OutboundProviderAttemptStore | None = None,
    ) -> None:
        self._registry = registry or get_connection_registry()
        self._connection_manager = connection_manager or get_connection_manager()
        self._connection_service = connection_service or get_connection_service()
        self._provider_registry = provider_registry or get_default_provider_registry()
        self._attempt_store = attempt_store

    def resolve_connection(self, *, message: CanonicalOutboundMessage, authenticated_instance: str | None,
                           restricted: bool = False) -> ResolvedOutboundConnection:
        record = resolve_channel_record(self._registry, channel_id=str(message.channel.id),
                                        authenticated_instance=authenticated_instance, restricted=restricted)
        provider = str(record.get("provider_id") or "").strip().lower()
        channel_type = str(record.get("channel_id") or "").strip().lower()
        runtime_name = str(record.get("legacy_name") or "").strip()
        connection_id = str(record.get("id") or "").strip()
        if (
            not runtime_name
            or channel_type != message.channel.channel_type
            or not _provider_matches(connection_provider=provider, channel_type=channel_type, core_provider=message.channel.provider)
        ):
            raise CanonicalOutboundError("Canonical transport does not match the resolved Gateway connection.", status_code=409, code="transport_mismatch")
        return ResolvedOutboundConnection(
            connection_id=connection_id,
            runtime_name=runtime_name,
            provider=provider,
            channel_type=channel_type,
        )

    async def deliver(self, *, message: CanonicalOutboundMessage, authenticated_instance: str | None,
                      restricted: bool = False) -> dict[str, Any]:
        logger.info(
            "canonical_outbound_received",
            channel_id=str(message.channel.id),
            channel_type=message.channel.channel_type,
            provider=message.channel.provider,
            message_kind=message.message.kind,
            idempotency_key=message.idempotency_key,
            correlation_id=message.trace.correlation_id,
        )
        connection = self.resolve_connection(message=message, authenticated_instance=authenticated_instance, restricted=restricted)
        from app.models.canonical_v2 import CanonicalOutboundV2
        is_v2 = isinstance(message, CanonicalOutboundV2)
        is_group = is_v2 and message.recipient.type == "group"
        if is_v2:
            from app.services.group_transport import require_policy
            record = self._registry.connection_record(connection.runtime_name)
            try:
                policy = require_policy(record, group_id=message.recipient.external_id if is_group else None)
                if message.connectionRef != connection.connection_id or message.bindingId != policy.bindingId:
                    raise ValueError("Binding mismatch")
            except (ValueError, TypeError, AttributeError):
                raise CanonicalOutboundError("Group transport binding or destination is not authorized.", status_code=403, code="group_not_authorized")
        if is_v2 and not is_group and not (message.recipient.external_id.isascii() and message.recipient.external_id.isdecimal()):
            raise CanonicalOutboundError("This Evolution API profile requires an explicit numeric direct destination; opaque IDs are never converted.", status_code=422, code="direct_destination_unsupported")
        # The bot only answers groups by quoting, in text. An advisor writes there like in WhatsApp.
        advisor = _is_advisor_send(message)
        if is_group and not advisor and message.replyTo is None:
            raise CanonicalOutboundError("Group responses require the source message quote.", status_code=422, code="group_quote_required")
        if is_group and not advisor and (message.message.kind != "text" or message.message.attachments):
            raise CanonicalOutboundError("Group outbound supports text only.", status_code=422, code="message_kind_unsupported")
        if is_group and advisor and (message.message.kind not in _ADVISOR_GROUP_KINDS or message.message.attachments):
            raise CanonicalOutboundError("Advisor group messages support text, location, contact and reaction only.", status_code=422, code="message_kind_unsupported")
        if not is_group and connection.channel_type == "whatsapp" and "@g.us" in message.recipient.external_id.lower():
            raise CanonicalOutboundError("Group destination requires explicit canonical-v2 group recipient.", status_code=422, code="group_contract_required")
        transport = (connection.provider, connection.channel_type)
        if message.message.kind == "template" and (is_v2 or transport != _META_WHATSAPP):
            raise CanonicalOutboundError("WhatsApp templates exist only on Meta (official API) WhatsApp channels.", status_code=422, code="provider_not_supported")
        sender = self._sender_for(transport=transport, connection=connection, message=message)
        recipient = message.recipient.external_id if is_v2 else _recipient_for_transport(transport, message.recipient.external_id)
        if restricted:
            reason = refusal(message, recipient)
            if reason is not None:
                logger.warning("canonical_outbound_restricted_refused", connection_id=connection.connection_id, reason=reason)
                raise CanonicalOutboundError("This key only sends text to its allowed numbers.", status_code=403, code=f"restricted_{reason}")
        attachment = _validate_message_for_transport(transport, message)
        correlation_id = message.trace.correlation_id or message.trace.request_id
        logger.info(
            "canonical_outbound_connection_resolved",
            connection_id=connection.connection_id,
            channel_id=str(message.channel.id),
            runtime_name=connection.runtime_name,
            provider=connection.provider,
            channel_type=connection.channel_type,
            correlation_id=correlation_id,
        )
        logger.info(
            "canonical_outbound_adapter_selected",
            connection_id=connection.connection_id,
            channel_id=str(message.channel.id),
            provider=connection.provider,
            channel_type=connection.channel_type,
            correlation_id=correlation_id,
        )

        attempt_store = self._attempt_store or get_outbound_provider_attempt_store()
        idempotency_scope = message.idempotency_key
        if is_v2:
            idempotency_scope = "v2:" + hashlib.sha256(json.dumps(
                [connection.connection_id, message.bindingId, message.recipient.type, message.idempotency_key],
                separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()
        if restricted:
            idempotency_scope = restricted_scope(message.idempotency_key)
        attempt, created = attempt_store.create_or_get_by_idempotency(
            instance=connection.runtime_name,
            provider=connection.provider,
            message_type=message.message.kind,
            recipient=recipient,
            text=f"template:{message.message.template.name}" if message.message.template else message.message.content,
            correlation_id=correlation_id,
            request_id=message.trace.request_id,
            provider_operation=_PROVIDER_OPERATIONS.get(message.message.kind, "canonical.outbound.sendMedia"),
            media={
                "kind": message.message.kind,
                "mimeType": attachment.mime_type if attachment else None,
                "fileName": attachment.filename if attachment else None,
                "source": "canonical_attachment",
            } if attachment else None,
            idempotency_key=idempotency_scope,
            canonical_channel_id=str(message.channel.id),
            canonical_recipient_external_id=message.recipient.external_id,
        )
        if not created:
            return self._duplicate_result(attempt=attempt, message=message, connection=connection)

        logger.info(
            "canonical_outbound_dispatch_started",
            connection_id=connection.connection_id,
            channel_id=str(message.channel.id),
            provider=connection.provider,
            channel_type=connection.channel_type,
            idempotency_key=message.idempotency_key,
            correlation_id=correlation_id,
        )
        try:
            _result, finalized = await execute_outbound_attempt(attempt=attempt, sender=sender, store=attempt_store)
        except CanonicalOutboundError:
            self._log_dispatch_failed(connection=connection, message=message, correlation_id=correlation_id, status_code=None)
            raise
        except MetaPlatformError as exc:
            self._log_dispatch_failed(connection=connection, message=message, correlation_id=correlation_id, status_code=exc.status_code)
            provider_fields = provider_error_fields(exc) if transport == _META_WHATSAPP else {}
            translated = translate_send_error(exc) if transport == _META_WHATSAPP else None
            status_code, code = translated or (exc.status_code, "provider_delivery_failed")
            raise CanonicalOutboundError("Provider rejected canonical outbound delivery.", status_code=status_code, code=code,
                                         provider=provider_fields) from exc
        except (ConnectionNotFoundError, UnsupportedConnectionProviderError, ValueError, RuntimeError) as exc:
            if transport == _META_INSTAGRAM:
                self._log_dispatch_failed(connection=connection, message=message, correlation_id=correlation_id, status_code=422)
                raise CanonicalOutboundError("Instagram outbound connection is not ready.", status_code=422, code="provider_configuration_invalid") from exc
            self._log_dispatch_failed(connection=connection, message=message, correlation_id=correlation_id, status_code=502)
            raise CanonicalOutboundError("Provider delivery failed.", status_code=502, code="provider_delivery_failed") from exc
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            safe_status = status_code if isinstance(status_code, int) else 502
            self._log_dispatch_failed(connection=connection, message=message, correlation_id=correlation_id, status_code=safe_status)
            raise CanonicalOutboundError("Provider delivery failed.", status_code=safe_status, code="provider_delivery_failed") from exc

        provider_message_id = finalized.get("providerMessageId")
        logger.info(
            "canonical_outbound_dispatch_success",
            connection_id=connection.connection_id,
            channel_id=str(message.channel.id),
            provider=connection.provider,
            channel_type=connection.channel_type,
            provider_message_id=provider_message_id,
            idempotency_key=message.idempotency_key,
            correlation_id=correlation_id,
        )
        return self._accepted_result(message=message, connection=connection, provider_message_id=provider_message_id)

    def _sender_for(
        self,
        *,
        transport: tuple[str, str],
        connection: ResolvedOutboundConnection,
        message: CanonicalOutboundMessage,
    ) -> Callable[[], Awaitable[dict[str, Any]]]:
        senders: dict[tuple[str, str], Callable[[], Awaitable[dict[str, Any]]]] = {
            _EVOLUTION_WHATSAPP: lambda: self._send_evolution(connection=connection, message=message),
            _META_INSTAGRAM: lambda: self._send_instagram(connection=connection, message=message),
            _META_WHATSAPP: lambda: self._send_meta_whatsapp(connection=connection, message=message),
        }
        sender = senders.get(transport)
        if sender is None:
            raise CanonicalOutboundError("No canonical outbound adapter is enabled for this provider/channel.", status_code=501, code="provider_not_implemented")
        return sender

    async def _send_evolution(self, *, connection: ResolvedOutboundConnection, message: CanonicalOutboundMessage) -> dict[str, Any]:
        from app.models.canonical_v2 import CanonicalOutboundV2
        is_v2 = isinstance(message, CanonicalOutboundV2)
        is_group = is_v2 and message.recipient.type == "group"
        number = (message.recipient.external_id if is_v2
                  else _recipient_for_transport(_EVOLUTION_WHATSAPP, message.recipient.external_id))
        attachment = _validate_message_for_transport(_EVOLUTION_WHATSAPP, message)
        payload = message.message
        quoted = _evolution_quoted(message, number=number, is_group=is_group)
        runtime = connection.runtime_name

        async def send(operation: str, body: dict[str, Any]) -> dict[str, Any]:
            return await self._connection_manager.send_message(runtime, operation, body)

        if payload.kind == "text":
            if quoted is not None:
                return await self._connection_manager.send_text(runtime, number, payload.content or "", quoted=quoted)
            return await self._connection_manager.send_text(runtime, number, payload.content or "")
        if payload.kind == "reaction":
            assert payload.reaction is not None
            target = payload.reaction.target
            key: dict[str, Any] = {
                "remoteJid": _chat_jid(target.chat_external_id, number=number, is_group=is_group),
                "fromMe": target.from_me,
                "id": target.provider_message_id,
            }
            if is_group and target.participant:
                key["participant"] = target.participant
            return await send("sendReaction", {"key": key, "reaction": payload.reaction.emoji})
        extra: dict[str, Any] = {"quoted": quoted} if quoted is not None else {}
        if payload.kind == "location":
            assert payload.location is not None
            location = payload.location
            return await send("sendLocation", {
                "number": number, "latitude": location.latitude, "longitude": location.longitude,
                "name": location.name or "", "address": location.address or "", **extra,
            })
        if payload.kind == "contact":
            return await send("sendContact", {"number": number, "contact": [
                {
                    "fullName": card.name,
                    "wuid": _evolution_number(card.phone),
                    "phoneNumber": card.phone,
                    **({"organization": card.organization} if card.organization else {}),
                }
                for card in payload.contacts
            ], **extra})
        assert attachment is not None
        if payload.kind == "sticker":
            return await send("sendSticker", {"number": number, "sticker": attachment.url or "", **extra})
        if quoted is not None:
            media = {"number": number, "mediatype": payload.kind, "media": attachment.url or "",
                     "mimetype": attachment.mime_type or "application/octet-stream",
                     "fileName": attachment.filename or "file.bin", "quoted": quoted}
            if payload.content:
                media["caption"] = payload.content
            return await send("sendMedia", media)
        return await self._connection_manager.send_media(
            connection.runtime_name,
            number,
            attachment.url or "",
            message.message.kind,
            attachment.mime_type or "application/octet-stream",
            attachment.filename or "file.bin",
            message.message.content or "",
        )

    async def _send_meta_whatsapp(self, *, connection: ResolvedOutboundConnection, message: CanonicalOutboundMessage) -> dict[str, Any]:
        from app.providers.whatsapp_official import get_official_whatsapp_provider

        provider = get_official_whatsapp_provider()
        number = _recipient_for_transport(_META_WHATSAPP, message.recipient.external_id)
        attachment = _validate_message_for_transport(_META_WHATSAPP, message)
        payload = message.message
        runtime = connection.runtime_name
        context_id = payload.reply_to.provider_message_id if payload.reply_to else None
        if payload.kind == "template":
            assert payload.template is not None
            return await provider.send_template(instance_name=runtime, number=number, template=_meta_template(payload.template))
        if payload.kind == "text":
            if context_id:
                return await provider.send_text(instance_name=runtime, number=number, text=payload.content or "", context_message_id=context_id)
            return await provider.send_text(instance_name=runtime, number=number, text=payload.content or "")
        if payload.kind == "reaction":
            assert payload.reaction is not None
            return await provider.send_structured(
                instance_name=runtime, number=number, message_type="reaction",
                body={"message_id": payload.reaction.target.provider_message_id, "emoji": payload.reaction.emoji},
            )
        if payload.kind == "location":
            assert payload.location is not None
            location = payload.location
            body: dict[str, Any] = {"latitude": location.latitude, "longitude": location.longitude}
            if location.name:
                body["name"] = location.name
            if location.address:
                body["address"] = location.address
            return await provider.send_structured(instance_name=runtime, number=number, message_type="location", body=body, context_message_id=context_id)
        if payload.kind == "contact":
            cards = [
                {
                    "name": {"formatted_name": card.name, "first_name": card.name},
                    "phones": [{"phone": card.phone, "wa_id": _evolution_number(card.phone), "type": "CELL"}],
                    **({"org": {"company": card.organization}} if card.organization else {}),
                }
                for card in payload.contacts
            ]
            return await provider.send_structured(instance_name=runtime, number=number, message_type="contacts", body=cards, context_message_id=context_id)
        assert attachment is not None
        if context_id:
            media_bytes = await _download_attachment(attachment.url or "")
            return await provider.send_media(
                instance_name=runtime, number=number, media_base64=base64.b64encode(media_bytes).decode("ascii"),
                media_type=payload.kind, mime_type=attachment.mime_type or "application/octet-stream",
                file_name=attachment.filename or "file.bin", caption=payload.content or "", context_message_id=context_id,
            )
        # Cloud API needs the bytes uploaded to Graph; the attachment URL is a short-lived Core delivery URL.
        payload = await _download_attachment(attachment.url or "")
        return await provider.send_media(
            instance_name=connection.runtime_name,
            number=number,
            media_base64=base64.b64encode(payload).decode("ascii"),
            media_type=message.message.kind,
            mime_type=attachment.mime_type or "application/octet-stream",
            file_name=attachment.filename or "file.bin",
            caption=message.message.content or "",
        )

    async def _send_instagram(self, *, connection: ResolvedOutboundConnection, message: CanonicalOutboundMessage) -> dict[str, Any]:
        if not connection.connection_id:
            raise CanonicalOutboundError("Instagram connection is missing its Gateway identity.", status_code=422, code="provider_configuration_invalid")
        adapter = self._provider_registry.get(provider_id="meta", channel_type="instagram")
        if not isinstance(adapter, MetaInstagramProvider):
            raise CanonicalOutboundError("No canonical outbound adapter is enabled for this provider/channel.", status_code=501, code="provider_not_implemented")
        return await self._connection_service.send_instagram_text(
            connection_id=connection.connection_id,
            external_id=message.recipient.external_id,
            text=message.message.content or "",
            provider=adapter,
        )

    def _duplicate_result(
        self,
        *,
        attempt: dict[str, Any],
        message: CanonicalOutboundMessage,
        connection: ResolvedOutboundConnection,
    ) -> dict[str, Any]:
        if attempt.get("semanticStatus") == "success" and attempt.get("deliveryState") == "accepted":
            logger.info(
                "canonical_outbound_idempotency_reused",
                connection_id=connection.connection_id,
                channel_id=str(message.channel.id),
                provider=connection.provider,
                idempotency_key=message.idempotency_key,
                provider_message_id=attempt.get("providerMessageId"),
            )
            return self._accepted_result(message=message, connection=connection, provider_message_id=attempt.get("providerMessageId"))
        raise CanonicalOutboundError(
            "A canonical outbound request with this idempotency key is already in progress or has an unresolved outcome.",
            status_code=409,
            code="idempotency_in_progress",
        )

    @staticmethod
    def _accepted_result(
        *,
        message: CanonicalOutboundMessage,
        connection: ResolvedOutboundConnection,
        provider_message_id: str | None,
    ) -> dict[str, Any]:
        return {
            "status": "accepted",
            "providerMessageId": provider_message_id,
            "idempotencyKey": message.idempotency_key,
            "trace": message.trace.model_dump(by_alias=True, mode="json"),
            "provider": connection.provider,
        }

    @staticmethod
    def _log_dispatch_failed(
        *,
        connection: ResolvedOutboundConnection,
        message: CanonicalOutboundMessage,
        correlation_id: str | None,
        status_code: int | None,
    ) -> None:
        logger.warning(
            "canonical_outbound_dispatch_failed",
            connection_id=connection.connection_id,
            channel_id=str(message.channel.id),
            provider=connection.provider,
            channel_type=connection.channel_type,
            idempotency_key=message.idempotency_key,
            correlation_id=correlation_id,
            status_code=status_code,
        )


def _recipient_for_transport(transport: tuple[str, str], external_id: str) -> str:
    mappers: dict[tuple[str, str], Callable[[str], str]] = {
        _EVOLUTION_WHATSAPP: _evolution_number,
        _META_INSTAGRAM: _opaque_external_id,
        _META_WHATSAPP: _evolution_number,
    }
    recipient = mappers[transport](external_id)
    if recipient:
        return recipient
    if transport in {_EVOLUTION_WHATSAPP, _META_WHATSAPP}:
        raise CanonicalOutboundError("WhatsApp recipient externalId is invalid.", status_code=422, code="recipient_invalid")
    raise CanonicalOutboundError("Instagram recipient externalId is invalid.", status_code=422, code="recipient_invalid")


def _validate_message_for_transport(transport: tuple[str, str], message: CanonicalOutboundMessage) -> Any | None:
    validators: dict[tuple[str, str], Callable[[CanonicalOutboundMessage], Any | None]] = {
        _EVOLUTION_WHATSAPP: _validate_whatsapp_message,
        _META_INSTAGRAM: _validate_instagram_text_message,
        _META_WHATSAPP: _validate_whatsapp_message,
    }
    return validators[transport](message)


async def _download_attachment(url: str) -> bytes:
    if not url.strip():
        raise CanonicalOutboundError("Canonical media delivery requires an attachment URL.", status_code=422, code="message_kind_unsupported")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=8.0), follow_redirects=True) as client:
            response = await client.get(url)
            response.raise_for_status()
    except httpx.HTTPError as exc:
        raise CanonicalOutboundError("The attachment could not be downloaded from Core.", status_code=502, code="attachment_unavailable") from exc
    if not response.content or len(response.content) > _MAX_OUTBOUND_MEDIA_BYTES:
        raise CanonicalOutboundError("The attachment is empty or too large.", status_code=422, code="attachment_invalid")
    return response.content


_MEDIA_KINDS = frozenset({"image", "video", "audio", "document", "sticker"})
_STRUCTURED_KINDS = frozenset({"reaction", "location", "contact"})
_PROVIDER_OPERATIONS = {
    "text": "canonical.outbound.sendText",
    "template": "canonical.outbound.sendTemplate",
    "reaction": "canonical.outbound.sendReaction",
    "location": "canonical.outbound.sendLocation",
    "contact": "canonical.outbound.sendContact",
    "sticker": "canonical.outbound.sendSticker",
}
_DIRECT_JID_SUFFIXES = ("@s.whatsapp.net", "@lid", "@c.us")


# What an advisor may send to a group from the panel: no files until Core stores group media.
_ADVISOR_GROUP_KINDS = frozenset({"text", "location", "contact", "reaction"})


def _is_advisor_send(message: CanonicalOutboundMessage) -> bool:
    """Core marks what a person wrote from the panel; the bot never sets it."""
    return message.metadata.get("origin") == "advisor"


def _chat_jid(candidate: str | None, *, number: str, is_group: bool) -> str:
    """The chat a quoted or reacted message lives in. It can never point outside the recipient's chat kind."""
    if is_group:
        return number
    value = str(candidate or "").strip()
    if value and value.lower().endswith(_DIRECT_JID_SUFFIXES) and value.count("@") == 1:
        return value
    return f"{number}@s.whatsapp.net"


def _evolution_quoted(message: CanonicalOutboundMessage, *, number: str, is_group: bool) -> dict[str, Any] | None:
    from app.models.canonical_v2 import CanonicalOutboundV2
    if isinstance(message, CanonicalOutboundV2) and message.replyTo:
        quote = message.replyTo
        return {"key": {"remoteJid": quote.chatExternalId, "id": quote.providerMessageId,
                        "participant": quote.authorExternalId, "fromMe": quote.fromMe},
                "message": {"conversation": quote.text}}
    ref = message.message.reply_to
    if ref is None:
        return None
    key: dict[str, Any] = {
        "remoteJid": _chat_jid(ref.chat_external_id, number=number, is_group=is_group),
        "id": ref.provider_message_id,
        "fromMe": ref.from_me,
    }
    if is_group and ref.participant:
        key["participant"] = ref.participant
    return {"key": key, "message": {"conversation": ref.text or ""}}


def _meta_template(template: Any) -> dict[str, Any]:
    """Cloud API ``template`` object: body parameters in order, quick-reply payloads by index."""
    components: list[dict[str, Any]] = []
    if template.parameters:
        components.append({"type": "body", "parameters": [{"type": "text", "text": value} for value in template.parameters]})
    for button in sorted(template.buttons, key=lambda item: item.index):
        components.append({"type": "button", "sub_type": "quick_reply", "index": str(button.index),
                           "parameters": [{"type": "payload", "payload": button.payload}]})
    result: dict[str, Any] = {"name": template.name, "language": {"code": template.language}}
    if components:
        result["components"] = components
    return result


def _validate_whatsapp_message(message: CanonicalOutboundMessage) -> Any | None:
    kind = message.message.kind
    attachment = message.message.attachments[0] if message.message.attachments else None
    if kind == "template":
        return None
    if kind == "text" or kind in _STRUCTURED_KINDS:
        if kind in _STRUCTURED_KINDS and attachment is not None:
            raise CanonicalOutboundError("This message kind carries no attachment.", status_code=422, code="message_kind_unsupported")
        return None
    if kind not in _MEDIA_KINDS or attachment is None or not (attachment.url or "").strip():
        raise CanonicalOutboundError("Canonical media delivery requires an attachment URL.", status_code=422, code="message_kind_unsupported")
    return attachment


def _validate_instagram_text_message(message: CanonicalOutboundMessage) -> None:
    if message.message.kind != "text" or message.message.attachments:
        raise CanonicalOutboundError("Canonical Instagram outbound currently supports text messages only.", status_code=422, code="message_kind_unsupported")
    return None


def _evolution_number(external_id: str) -> str:
    """Map the canonical WhatsApp identity to Evolution's number field here only."""
    return "".join(character for character in str(external_id or "") if character.isdigit())


def _opaque_external_id(external_id: str) -> str:
    """Preserve an Instagram recipient exactly; it is not a phone or JID."""
    # ``externalId`` is an opaque Core-owned identifier.  Whitespace-only
    # values are invalid, but otherwise it must arrive at Meta byte-for-byte
    # as Core supplied it (no trim, number conversion, or JID normalization).
    value = str(external_id or "")
    return value if value.strip() else ""
