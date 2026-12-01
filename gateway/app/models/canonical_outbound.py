"""B5 Core -> Gateway outbound contract.

This DTO deliberately has no Evolution fields.  Provider-specific mapping is
owned by Gateway delivery handlers only.
"""
from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictStr, model_validator


ProviderCode = Literal["evolution", "meta"]
ChannelType = Literal["whatsapp", "instagram"]
MessageKind = Literal["text", "image", "video", "audio", "document", "sticker", "reaction", "location", "contact", "template", "unknown"]


class _CanonicalModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class CanonicalTrace(_CanonicalModel):
    request_id: StrictStr | None = Field(default=None, alias="requestId", max_length=255)
    correlation_id: StrictStr | None = Field(default=None, alias="correlationId", max_length=255)


class CanonicalAttachment(_CanonicalModel):
    kind: MessageKind
    provider_media_id: StrictStr | None = Field(default=None, alias="providerMediaId", max_length=255)
    url: StrictStr | None = Field(default=None, max_length=4096)
    mime_type: StrictStr | None = Field(default=None, alias="mimeType", max_length=255)
    filename: StrictStr | None = Field(default=None, max_length=1024)
    size: int | None = Field(default=None, ge=0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class CanonicalOutboundChannel(_CanonicalModel):
    id: UUID
    channel_type: ChannelType = Field(alias="type")
    provider: ProviderCode


class CanonicalRecipient(_CanonicalModel):
    external_id: StrictStr = Field(alias="externalId", min_length=1, max_length=255)


class CanonicalMessageRef(_CanonicalModel):
    """A message already in the chat, by the provider's own id (a reply or a reaction target)."""
    provider_message_id: StrictStr = Field(alias="providerMessageId", min_length=1, max_length=255)
    from_me: bool = Field(default=False, alias="fromMe")
    # The chat id the provider used for that message (e.g. an @lid JID); the recipient is used when empty.
    chat_external_id: StrictStr | None = Field(default=None, alias="chatExternalId", max_length=255)
    # Group author of the referenced message (its JID); direct chats leave it empty.
    participant: StrictStr | None = Field(default=None, max_length=255)
    text: StrictStr | None = Field(default=None, max_length=4096)


class CanonicalReaction(_CanonicalModel):
    target: CanonicalMessageRef
    # An empty emoji removes the reaction, as WhatsApp does.
    emoji: StrictStr = Field(max_length=32)


class CanonicalLocation(_CanonicalModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    name: StrictStr | None = Field(default=None, max_length=255)
    address: StrictStr | None = Field(default=None, max_length=1024)


class CanonicalContactCard(_CanonicalModel):
    name: StrictStr = Field(min_length=1, max_length=255)
    phone: StrictStr = Field(min_length=6, max_length=32, pattern=r"^\+?[0-9 ()\-]{6,32}$")
    organization: StrictStr | None = Field(default=None, max_length=255)


class CanonicalTemplateButton(_CanonicalModel):
    """Payload returned by Meta when the contact taps the quick-reply button at ``index``."""
    index: int = Field(ge=0, le=9)
    payload: StrictStr = Field(min_length=1, max_length=256)


class CanonicalTemplate(_CanonicalModel):
    """An approved WhatsApp (Meta) template: whatsapp-templates-v1."""
    name: StrictStr = Field(min_length=1, max_length=512, pattern=r"^[a-z0-9_]+$")
    language: StrictStr = Field(min_length=2, max_length=16, pattern=r"^[a-z]{2,3}(_[A-Z]{2})?$")
    # Body variables in order: {{1}}, {{2}}...
    parameters: list[StrictStr] = Field(default_factory=list, max_length=20)
    buttons: list[CanonicalTemplateButton] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def _valid_values(self) -> "CanonicalTemplate":
        if any(not value.strip() or len(value) > 1024 for value in self.parameters):
            raise ValueError("template parameters must be 1-1024 characters")
        indexes = [button.index for button in self.buttons]
        if len(indexes) != len(set(indexes)):
            raise ValueError("template button indexes must be unique")
        return self


class CanonicalOutboundPayload(_CanonicalModel):
    kind: MessageKind
    content: StrictStr | None = None
    attachments: list[CanonicalAttachment] = Field(default_factory=list)
    reply_to: CanonicalMessageRef | None = Field(default=None, alias="replyTo")
    reaction: CanonicalReaction | None = None
    location: CanonicalLocation | None = None
    contacts: list[CanonicalContactCard] = Field(default_factory=list, max_length=5)
    template: CanonicalTemplate | None = None

    @model_validator(mode="after")
    def _requires_content_for_text(self) -> "CanonicalOutboundPayload":
        if (self.kind == "template") != (self.template is not None):
            raise ValueError("message.template is required for template messages, and only for them")
        if self.kind == "template" and (
            self.content or self.attachments or self.reply_to or self.reaction or self.location or self.contacts
        ):
            raise ValueError("A template message carries only message.template")
        if self.kind == "text" and not (self.content or "").strip():
            raise ValueError("message.content is required for text messages")
        if (self.kind == "reaction") != (self.reaction is not None):
            raise ValueError("message.reaction is required for reaction messages, and only for them")
        if (self.kind == "location") != (self.location is not None):
            raise ValueError("message.location is required for location messages, and only for them")
        if (self.kind == "contact") != bool(self.contacts):
            raise ValueError("message.contacts is required for contact messages, and only for them")
        if self.kind == "reaction" and self.reply_to is not None:
            raise ValueError("A reaction cannot quote a message")
        return self


class CanonicalOutboundMessage(_CanonicalModel):
    channel: CanonicalOutboundChannel
    recipient: CanonicalRecipient
    message: CanonicalOutboundPayload
    idempotency_key: StrictStr = Field(alias="idempotencyKey", min_length=1, max_length=255)
    metadata: dict[str, Any] = Field(default_factory=dict)
    trace: CanonicalTrace = Field(default_factory=CanonicalTrace)

    @model_validator(mode="after")
    def _reject_sensitive_metadata(self) -> "CanonicalOutboundMessage":
        _assert_no_secrets(self.metadata)
        return self


def _assert_no_secrets(value: object) -> None:
    if not isinstance(value, dict):
        return
    forbidden = {"access_token", "refresh_token", "api_key", "apikey", "authorization", "password", "secret"}
    for key, nested in value.items():
        if str(key).strip().lower().replace("-", "_") in forbidden:
            raise ValueError("Canonical metadata must not contain credentials.")
        _assert_no_secrets(nested)
