from __future__ import annotations

import hashlib
import json
import os
import secrets
import tempfile
import time
from base64 import urlsafe_b64encode
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import get_settings
from app.core.logging import get_logger
from app.services.audit import audit_event

logger = get_logger(__name__)


def _dedupe(materials: list[str]) -> list[str]:
    result: list[str] = []
    for item in materials:
        if item and item not in result:
            result.append(item)
    return result


def _fernet(material: str) -> Fernet:
    return Fernet(urlsafe_b64encode(hashlib.sha256(material.encode("utf-8")).digest()))


def _open_with(materials: list[str], ciphertext: str) -> tuple[str, int] | None:
    """Plaintext and the index of the key that opened it, or None."""
    for index, material in enumerate(materials):
        try:
            return _fernet(material).decrypt(ciphertext.encode("ascii")).decode("utf-8"), index
        except (InvalidToken, UnicodeDecodeError, UnicodeEncodeError, ValueError):
            continue
    return None


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


_BLOCKED_METADATA_KEYS = {
    "cloudApiActive",
    "coexistence",
    "coexistenceState",
    "health",
    "healthChecks",
    "lifecycleSignals",
    "permissionsInsufficient",
    "status",
    "tokenConfigured",
    "tokenExpired",
    "tokenStatus",
    "webhookConfigured",
    "webhookInvalid",
    "webhookStatus",
    "whatsappBusinessAppAvailable",
}


def _sanitize_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(metadata, dict):
        return {}
    return {str(key): value for key, value in metadata.items() if str(key) not in _BLOCKED_METADATA_KEYS}


@dataclass(frozen=True)
class OfficialCredentialRecord:
    instance_name: str
    phone_number_id: str
    business_account_id: str
    access_token_ref: str
    access_token_hash: str | None = None
    has_registration_pin: bool = False
    source: str = "unknown"
    created_at: str | None = None
    updated_at: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def public_dict(self) -> dict[str, Any]:
        return {
            "instanceName": self.instance_name,
            "phoneNumberId": self.phone_number_id,
            "businessAccountId": self.business_account_id,
            "accessTokenRef": self.access_token_ref,
            "hasAccessTokenHash": bool(self.access_token_hash),
            # Never expose the WhatsApp two-step-verification PIN through the
            # connection or diagnostics APIs.  This boolean is enough for
            # support to know that a reusable PIN was safely persisted.
            "hasRegistrationPin": self.has_registration_pin,
            "source": self.source,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ProviderAccountReference:
    """The Gateway-owned account identity at a provider.

    It intentionally has no relationship to a recipient/contact external ID.
    All identifiers remain opaque strings: callers must not apply phone or JID
    normalization here.
    """

    provider_id: str
    channel_type: str
    provider_account_id: str

    def __post_init__(self) -> None:
        for field_name, value in (
            ("provider_id", self.provider_id),
            ("channel_type", self.channel_type),
            ("provider_account_id", self.provider_account_id),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} is required")

    def storage_key(self) -> str:
        return f"{self.provider_id.strip().lower()}:{self.channel_type.strip().lower()}:{self.provider_account_id}"


@dataclass(frozen=True)
class ProviderCredentialRecord:
    """Encrypted credential metadata for a provider account, without OAuth flow."""

    account: ProviderAccountReference
    access_token_ref: str
    access_token_hash: str | None = None
    source: str = "unknown"
    scopes: tuple[str, ...] = ()
    expires_at: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def public_dict(self) -> dict[str, Any]:
        return {
            "provider": self.account.provider_id,
            "channelType": self.account.channel_type,
            "providerAccountId": self.account.provider_account_id,
            "accessTokenRef": self.access_token_ref,
            "hasAccessTokenHash": bool(self.access_token_hash),
            "source": self.source,
            "scopes": list(self.scopes),
            "expiresAt": self.expires_at,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "metadata": dict(self.metadata),
        }

    def expiry_state(self, *, now: datetime | None = None) -> str:
        if not self.expires_at:
            return "active"
        try:
            expiry = datetime.fromisoformat(self.expires_at.replace("Z", "+00:00"))
        except ValueError:
            return "unknown"
        current = now or datetime.now(timezone.utc)
        if expiry <= current:
            return "expired"
        if (expiry - current).total_seconds() <= 7 * 24 * 60 * 60:
            return "expiring"
        return "active"


class CredentialManager:
    def _path(self) -> str:
        return get_settings().official_credentials_path

    def _load(self) -> dict[str, Any]:
        path = self._path()
        if not os.path.exists(path):
            return {"official": {}, "providerAccounts": {}}
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            if isinstance(payload, dict) and isinstance(payload.get("official"), dict):
                provider_accounts = payload.get("providerAccounts")
                return {
                    **payload,
                    "providerAccounts": provider_accounts if isinstance(provider_accounts, dict) else {},
                }
        except Exception as exc:
            logger.warning("credential_store_load_failed", path=path, error=str(exc))
        return {"official": {}, "providerAccounts": {}}

    def official_store_is_readable(self) -> bool:
        """False when the store exists but cannot be read, which `_load` reports as empty."""
        try:
            with open(self._path(), "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except FileNotFoundError:
            return True
        except (OSError, ValueError):
            return False
        return isinstance(payload, dict) and isinstance(payload.get("official"), dict)

    def _save(self, payload: dict[str, Any]) -> None:
        """Replace the store atomically; each write gets its own private (0600) temporary file."""
        path = self._path()
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=True, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
            raise

    @staticmethod
    def _official_materials() -> list[str]:
        """Current official key first, then the previous one, which only decrypts.

        The Gateway API key is used only while there is no dedicated
        OFFICIAL_CREDENTIALS_ENCRYPTION_KEY; with one, it opens nothing. To move
        from it to a dedicated key, configure it as the previous key. Without a
        current key the list is empty: the previous key never encrypts.
        """
        settings = get_settings()
        configured_key = str(getattr(settings, "official_credentials_encryption_key", "") or "").strip()
        previous_key = str(getattr(settings, "official_credentials_previous_encryption_key", "") or "").strip()
        fallback_key = str(getattr(settings, "gateway_api_key", "") or "").strip()
        primary = configured_key or fallback_key
        if not primary:
            return []
        return _dedupe([primary, previous_key])

    @staticmethod
    def _provider_materials() -> list[str]:
        """Dedicated provider key and its previous one, or (outside production) the official chain.

        The previous key only decrypts, and only next to a dedicated key.
        """
        settings = get_settings()
        dedicated = str(getattr(settings, "provider_credentials_encryption_key", "") or "").strip()
        if dedicated:
            previous = str(getattr(settings, "provider_credentials_previous_encryption_key", "") or "").strip()
            return _dedupe([dedicated, previous])
        environment = str(getattr(settings, "environment", "development") or "development").strip().lower()
        if environment in {"production", "prod"}:
            raise RuntimeError("PROVIDER_CREDENTIALS_ENCRYPTION_KEY is required in production")
        return CredentialManager._official_materials()

    def _cipher(self) -> Fernet:
        """Return the local at-rest cipher without ever logging key material."""
        materials = self._official_materials()
        if not materials:
            raise RuntimeError("No hay clave configurada para cifrar credenciales oficiales")
        return _fernet(materials[0])

    def _provider_cipher(self) -> Fernet:
        """Use dedicated material for OAuth provider-account credentials.

        Compatibility fallback is intentionally limited to development/test.
        """
        materials = self._provider_materials()
        if not materials:
            raise RuntimeError("No hay clave configurada para cifrar credenciales de provider")
        return _fernet(materials[0])

    def _encrypt_secret(self, secret: str) -> str:
        return self._cipher().encrypt(secret.encode("utf-8")).decode("ascii")

    def _decrypt_secret(self, ciphertext: str, *, secret_name: str) -> str:
        materials = self._official_materials()
        if not materials:
            raise RuntimeError("No hay clave configurada para cifrar credenciales oficiales")
        opened = _open_with(materials, ciphertext)
        if opened is None:
            raise RuntimeError(f"No se pudo descifrar {secret_name}; reconecta WhatsApp Oficial")
        return opened[0]

    def reencrypt_stored_credentials(self) -> dict[str, int]:
        """Re-encrypt with the current key every stored secret an older key opens.

        Unreadable values are kept untouched and counted; values are never
        logged. Runs at startup, before any worker writes to the store.
        """
        payload = self._load()
        migrated = 0
        unreadable = 0
        official_materials = self._official_materials()
        targets: list[tuple[dict[str, Any], str, list[str]]] = []
        for record in payload["official"].values():
            if isinstance(record, dict):
                for field_name in ("accessTokenCiphertext", "registrationPinCiphertext"):
                    targets.append((record, field_name, official_materials))
        provider_records = [record for record in payload.get("providerAccounts", {}).values() if isinstance(record, dict)]
        if provider_records:
            try:
                provider_materials = self._provider_materials()
            except RuntimeError:
                # A provider configuration error must not stop the official
                # credentials from leaving the old key: those are counted only.
                provider_materials = []
            targets.extend((record, "accessTokenCiphertext", provider_materials) for record in provider_records)
        for record, field_name, materials in targets:
            ciphertext = record.get(field_name)
            if not isinstance(ciphertext, str) or not ciphertext.strip():
                continue
            opened = _open_with(materials, ciphertext)
            if opened is None:
                unreadable += 1
                continue
            plaintext, index = opened
            if index == 0:
                continue
            record[field_name] = _fernet(materials[0]).encrypt(plaintext.encode("utf-8")).decode("ascii")
            migrated += 1
        if migrated:
            self._save(payload)
        if unreadable:
            logger.error("credential_store_values_unreadable", values=unreadable)
        return {"migrated": migrated, "unreadable": unreadable}

    def _encrypt_access_token(self, access_token: str) -> str:
        return self._encrypt_secret(access_token)

    def _decrypt_access_token(self, ciphertext: str) -> str:
        return self._decrypt_secret(ciphertext, secret_name="la credencial oficial")

    def _encrypt_provider_access_token(self, access_token: str) -> str:
        return self._provider_cipher().encrypt(access_token.encode("utf-8")).decode("ascii")

    def _decrypt_provider_access_token(self, ciphertext: str) -> str:
        materials = self._provider_materials()
        if not materials:
            raise RuntimeError("No hay clave configurada para cifrar credenciales de provider")
        opened = _open_with(materials, ciphertext)
        if opened is None:
            raise RuntimeError("No se pudo descifrar la credencial del provider; reconecta la cuenta")
        return opened[0]

    def upsert_official_credentials(
        self,
        *,
        instance_name: str,
        access_token: str,
        phone_number_id: str,
        business_account_id: str,
        source: str,
        metadata: dict[str, Any] | None = None,
    ) -> OfficialCredentialRecord:
        now = _now_iso()
        payload = self._load()
        official = payload["official"]
        previous = official.get(instance_name) if isinstance(official.get(instance_name), dict) else {}
        access_token_ref = f"meta://waba/{business_account_id}/phones/{phone_number_id}/token"
        is_same_phone = str(previous.get("phoneNumberId") or "") == phone_number_id
        record = {
            "instanceName": instance_name,
            "phoneNumberId": phone_number_id,
            "businessAccountId": business_account_id,
            "accessTokenRef": access_token_ref,
            "accessTokenHash": _hash_secret(access_token),
            "accessTokenCiphertext": self._encrypt_access_token(access_token),
            # Credential updates (for example, a fresh OAuth token during a
            # resumed onboarding) must not rotate the PIN that Meta already
            # associates with this phone number. A different phone number is
            # a new Cloud registration and therefore gets a new PIN.
            "registrationPinCiphertext": previous.get("registrationPinCiphertext") if is_same_phone else None,
            "source": source,
            "createdAt": previous.get("createdAt") or now,
            "updatedAt": now,
            "metadata": _sanitize_metadata(metadata),
        }
        official[instance_name] = record
        self._save(payload)
        audit_event("official_credentials_upserted", instance=instance_name, source=source, phoneNumberId=phone_number_id, businessAccountId=business_account_id)
        return self._record_from_dict(record)

    def get_official_credentials_info(self, instance_name: str) -> OfficialCredentialRecord | None:
        record = self._load()["official"].get(instance_name)
        if not isinstance(record, dict):
            return None
        return self._record_from_dict(record)

    def get_official_access_token(self, instance_name: str) -> str | None:
        """Resolve the encrypted token solely for the outbound Graph request."""
        record = self._load()["official"].get(instance_name)
        if not isinstance(record, dict):
            return None
        ciphertext = record.get("accessTokenCiphertext")
        if not isinstance(ciphertext, str) or not ciphertext.strip():
            return None
        return self._decrypt_access_token(ciphertext)

    def upsert_provider_credentials(
        self,
        *,
        account: ProviderAccountReference,
        access_token: str,
        access_token_ref: str,
        source: str,
        scopes: tuple[str, ...] | list[str] = (),
        expires_at: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ProviderCredentialRecord:
        """Persist a generic provider-account credential for a later flow.

        G1 deliberately supplies no OAuth/token refresh behavior; this is only
        the encrypted storage contract required by those future phases.
        """
        if not isinstance(access_token, str) or not access_token.strip():
            raise ValueError("access_token is required")
        if not isinstance(access_token_ref, str) or not access_token_ref.strip():
            raise ValueError("access_token_ref is required")
        now = _now_iso()
        payload = self._load()
        records = payload.setdefault("providerAccounts", {})
        key = account.storage_key()
        previous = records.get(key) if isinstance(records.get(key), dict) else {}
        record = {
            "provider": account.provider_id.strip().lower(),
            "channelType": account.channel_type.strip().lower(),
            "providerAccountId": account.provider_account_id,
            "accessTokenRef": access_token_ref.strip(),
            "accessTokenHash": _hash_secret(access_token),
            "accessTokenCiphertext": self._encrypt_provider_access_token(access_token),
            "source": str(source or "unknown"),
            "scopes": sorted({str(scope).strip() for scope in scopes if str(scope).strip()}),
            "expiresAt": expires_at,
            "createdAt": previous.get("createdAt") or now,
            "updatedAt": now,
            "metadata": _sanitize_metadata(metadata),
        }
        records[key] = record
        self._save(payload)
        audit_event(
            "provider_account_credentials_upserted",
            provider=record["provider"],
            channelType=record["channelType"],
            providerAccountId=record["providerAccountId"],
            source=record["source"],
        )
        return self._provider_record_from_dict(record)

    def list_provider_credentials(self, provider_id: str, channel_type: str) -> list[ProviderCredentialRecord]:
        records = self._load().get("providerAccounts", {})
        return [self._provider_record_from_dict(record) for record in records.values()
                if isinstance(record, dict) and record.get("provider") == provider_id and record.get("channelType") == channel_type]

    def mark_provider_credentials_expired(self, account: ProviderAccountReference) -> None:
        payload = self._load()
        record = payload.get("providerAccounts", {}).get(account.storage_key())
        if isinstance(record, dict):
            record["expiresAt"] = _now_iso()
            record["updatedAt"] = _now_iso()
            self._save(payload)

    def get_provider_credentials(self, account: ProviderAccountReference) -> ProviderCredentialRecord | None:
        record = self._load().get("providerAccounts", {}).get(account.storage_key())
        return self._provider_record_from_dict(record) if isinstance(record, dict) else None

    def get_provider_access_token(self, account: ProviderAccountReference) -> str | None:
        record = self._load().get("providerAccounts", {}).get(account.storage_key())
        ciphertext = record.get("accessTokenCiphertext") if isinstance(record, dict) else None
        if not isinstance(ciphertext, str) or not ciphertext.strip():
            return None
        return self._decrypt_provider_access_token(ciphertext)

    def delete_provider_credentials(self, account: ProviderAccountReference) -> bool:
        payload = self._load()
        records = payload.get("providerAccounts") if isinstance(payload.get("providerAccounts"), dict) else {}
        if account.storage_key() not in records:
            return False
        records.pop(account.storage_key(), None)
        payload["providerAccounts"] = records
        self._save(payload)
        audit_event(
            "provider_account_credentials_deleted",
            provider=account.provider_id,
            channelType=account.channel_type,
            providerAccountId=account.provider_account_id,
        )
        return True

    def get_or_create_registration_pin(self, instance_name: str, provided_pin: str | None = None) -> str:
        """Return the encrypted-at-rest 2FA PIN for a Cloud phone registration.

        If ``provided_pin`` is supplied (the number owner entered their existing
        two-step-verification PIN, or chose a new one), it is validated, stored
        and returned, overriding any previously generated value. Otherwise the
        stored PIN is returned, or a random one is generated only after the
        credential record exists, so an interrupted first registration can retry
        with exactly the same PIN. PIN values intentionally never leave this
        method except for the immediate outbound Graph API request.
        """
        payload = self._load()
        record = payload["official"].get(instance_name)
        if not isinstance(record, dict):
            raise RuntimeError("No hay credenciales oficiales para guardar el PIN de registro")

        if provided_pin is not None:
            pin = str(provided_pin).strip()
            if len(pin) != 6 or not pin.isascii() or not pin.isdigit():
                raise RuntimeError("El PIN debe contener exactamente seis digitos")
            record["registrationPinCiphertext"] = self._encrypt_secret(pin)
            record["updatedAt"] = _now_iso()
            self._save(payload)
            audit_event("official_registration_pin_set", instance=instance_name)
            return pin

        ciphertext = record.get("registrationPinCiphertext")
        if isinstance(ciphertext, str) and ciphertext.strip():
            pin = self._decrypt_secret(ciphertext, secret_name="el PIN de registro")
            if len(pin) == 6 and pin.isascii() and pin.isdigit():
                return pin
            raise RuntimeError("El PIN de registro almacenado no tiene seis digitos; reconecta WhatsApp Oficial")

        # A six-digit 2FA PIN has a deliberately small domain by Meta's API
        # contract.  `secrets` provides cryptographic randomness; the range
        # keeps its serialized representation at exactly six digits.
        pin = str(secrets.randbelow(900_000) + 100_000)
        record["registrationPinCiphertext"] = self._encrypt_secret(pin)
        record["updatedAt"] = _now_iso()
        self._save(payload)
        audit_event("official_registration_pin_created", instance=instance_name)
        return pin

    def find_instance_by_phone_number_id(self, phone_number_id: str) -> str | None:
        """Resolve the Cloud API phone id supplied by Meta to a Gateway instance."""
        target = str(phone_number_id or "").strip()
        if not target:
            return None
        for instance_name, record in self._load()["official"].items():
            if isinstance(record, dict) and str(record.get("phoneNumberId") or "").strip() == target:
                return str(instance_name)
        return None

    def find_instances_by_business_account_id(self, business_account_id: str) -> list[str]:
        """Every Gateway instance on a WABA: templates and their webhooks belong to the WABA."""
        target = str(business_account_id or "").strip()
        if not target:
            return []
        return sorted(
            str(instance_name)
            for instance_name, record in self._load()["official"].items()
            if isinstance(record, dict) and str(record.get("businessAccountId") or "").strip() == target
        )

    def delete_official_credentials(self, instance_name: str) -> None:
        payload = self._load()
        official = payload["official"]
        if instance_name in official:
            official.pop(instance_name, None)
            self._save(payload)
            audit_event("official_credentials_deleted", instance=instance_name)

    def _record_from_dict(self, record: dict[str, Any]) -> OfficialCredentialRecord:
        return OfficialCredentialRecord(
            instance_name=str(record.get("instanceName") or ""),
            phone_number_id=str(record.get("phoneNumberId") or ""),
            business_account_id=str(record.get("businessAccountId") or ""),
            access_token_ref=str(record.get("accessTokenRef") or ""),
            access_token_hash=str(record.get("accessTokenHash") or "") or None,
            has_registration_pin=bool(str(record.get("registrationPinCiphertext") or "").strip()),
            source=str(record.get("source") or "unknown"),
            created_at=record.get("createdAt"),
            updated_at=record.get("updatedAt"),
            metadata=record.get("metadata") if isinstance(record.get("metadata"), dict) else {},
        )

    def _provider_record_from_dict(self, record: dict[str, Any]) -> ProviderCredentialRecord:
        account = ProviderAccountReference(
            provider_id=str(record.get("provider") or ""),
            channel_type=str(record.get("channelType") or ""),
            provider_account_id=str(record.get("providerAccountId") or ""),
        )
        raw_scopes = record.get("scopes") if isinstance(record.get("scopes"), list) else []
        return ProviderCredentialRecord(
            account=account,
            access_token_ref=str(record.get("accessTokenRef") or ""),
            access_token_hash=str(record.get("accessTokenHash") or "") or None,
            source=str(record.get("source") or "unknown"),
            scopes=tuple(str(scope) for scope in raw_scopes),
            expires_at=str(record["expiresAt"]) if record.get("expiresAt") else None,
            created_at=str(record["createdAt"]) if record.get("createdAt") else None,
            updated_at=str(record["updatedAt"]) if record.get("updatedAt") else None,
            metadata=record.get("metadata") if isinstance(record.get("metadata"), dict) else {},
        )


def get_credential_manager() -> CredentialManager:
    return CredentialManager()
