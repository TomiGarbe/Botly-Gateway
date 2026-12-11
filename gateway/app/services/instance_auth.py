from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from base64 import urlsafe_b64encode
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_LOCK = threading.Lock()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _storage_path() -> Path:
    settings = get_settings()
    return Path(settings.instance_api_keys_path).resolve()


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _masked(token: str) -> str:
    if len(token) <= 10:
        return "*" * len(token)
    return f"{token[:7]}...{token[-4:]}"


def _empty_store() -> dict[str, Any]:
    return {"instances": {}}


def _read_store_unlocked() -> dict[str, Any]:
    path = _storage_path()
    if not path.exists():
        return _empty_store()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.error("instance_auth_store_read_failed", error=str(exc))
        return _empty_store()
    if not isinstance(raw, dict):
        return _empty_store()
    instances = raw.get("instances")
    if not isinstance(instances, dict):
        return _empty_store()
    return {"instances": instances}


def _write_store_unlocked(store: dict[str, Any]) -> None:
    """Replace the store atomically; the temporary file is private from birth."""
    path = _storage_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f"{path.suffix}.tmp")
    temporary.unlink(missing_ok=True)  # a leftover from a crash, never followed
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(store, ensure_ascii=True, indent=2))
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def _key_materials() -> list[str]:
    """Current key first, then keys only used to read pre-rotation values."""
    settings = get_settings()
    configured_key = str(getattr(settings, "instance_api_keys_encryption_key", "") or "").strip()
    previous_key = str(getattr(settings, "instance_api_keys_previous_encryption_key", "") or "").strip()
    fallback_key = str(getattr(settings, "gateway_api_key", "") or "").strip()
    primary_key = configured_key or fallback_key
    if not primary_key:
        # The previous key must never become the one that encrypts.
        return []
    materials: list[str] = []
    for item in (primary_key, previous_key, fallback_key):
        if item and item not in materials:
            materials.append(item)
    return materials


def _fernet(material: str) -> Fernet:
    return Fernet(urlsafe_b64encode(hashlib.sha256(material.encode("utf-8")).digest()))


def _cipher() -> Fernet:
    """Build the at-rest cipher without storing or logging key material."""
    materials = _key_materials()
    if not materials:
        raise RuntimeError("No hay clave configurada para cifrar las API keys de instancia")
    return _fernet(materials[0])


def _encrypt_token(token: str) -> str:
    return _cipher().encrypt(token.encode("utf-8")).decode("ascii")


def _decrypt_with_index(ciphertext: str) -> tuple[str, int] | None:
    """Plaintext and the index of the key that opened it, or None."""
    for index, material in enumerate(_key_materials()):
        try:
            return _fernet(material).decrypt(ciphertext.encode("ascii")).decode("utf-8"), index
        except (InvalidToken, UnicodeDecodeError, ValueError):
            continue
    return None


def _decrypt_token(ciphertext: object) -> str | None:
    if not isinstance(ciphertext, str) or not ciphertext:
        return None
    opened = _decrypt_with_index(ciphertext)
    if opened is None:
        logger.warning("instance_api_key_decryption_failed")
        return None
    return opened[0]


def reencrypt_instance_api_keys() -> dict[str, int]:
    """Re-encrypt with the current key every stored API key an older key opens.

    Only the reveal copy changes: authentication compares hashes, so it keeps
    working whatever happens here. Unreadable records are kept as they are and
    counted; values are never logged.
    """
    migrated = 0
    unreadable = 0
    with _LOCK:
        store = _read_store_unlocked()
        for record in store["instances"].values():
            if not isinstance(record, dict):
                continue
            ciphertext = record.get("apiKeyCiphertext")
            if not isinstance(ciphertext, str) or not ciphertext:
                continue
            opened = _decrypt_with_index(ciphertext)
            if opened is None:
                unreadable += 1
                continue
            plaintext, index = opened
            if index == 0:
                continue
            record["apiKeyCiphertext"] = _encrypt_token(plaintext)
            migrated += 1
        if migrated:
            _write_store_unlocked(store)
    if unreadable:
        logger.error("instance_api_keys_unreadable", records=unreadable)
    return {"migrated": migrated, "unreadable": unreadable}


def _new_token() -> str:
    return f"inst_{secrets.token_urlsafe(32)}"


def _new_record(instance_name: str, instance_id: str | None = None) -> tuple[dict[str, Any], str]:
    token = _new_token()
    now = _now_iso()
    return (
        {
            "instanceId": instance_id or instance_name,
            "createdAt": now,
            "lastUsedAt": None,
            "enabled": True,
            "apiKeyHash": _hash_token(token),
            "apiKeyPrefix": token[:12],
            "apiKeyCiphertext": _encrypt_token(token),
        },
        token,
    )


def ensure_instance_key(
    instance_name: str, instance_id: str | None = None, *, replace_revoked: bool = False
) -> dict[str, Any]:
    with _LOCK:
        store = _read_store_unlocked()
        instances = store["instances"]
        record = instances.get(instance_name)
        if isinstance(record, dict) and record.get("apiKeyHash"):
            if instance_id:
                record["instanceId"] = instance_id
                _write_store_unlocked(store)
            return {"created": False, "instance": instance_name}
        if isinstance(record, dict) and record.get("enabled") is False and not replace_revoked:
            # Revoked on purpose (revoke_instance_key is the only writer of enabled=False): listing
            # instances or opening the key screen must not hand out a new one. Only enable,
            # regenerate or a freshly created instance (replace_revoked) bring it back.
            return {"created": False, "instance": instance_name, "revoked": True}

        new_record, _ = _new_record(instance_name, instance_id=instance_id)
        instances[instance_name] = new_record
        _write_store_unlocked(store)
        logger.info("instance_api_key_auto_created", instance=instance_name)
        return {"created": True, "instance": instance_name}


def create_or_regenerate_instance_key(instance_name: str, instance_id: str | None = None) -> dict[str, Any]:
    with _LOCK:
        store = _read_store_unlocked()
        token_record, token = _new_record(instance_name, instance_id=instance_id)
        store["instances"][instance_name] = token_record
        _write_store_unlocked(store)
    logger.info("instance_api_key_regenerated", instance=instance_name)
    return get_instance_key_info(instance_name, reveal=False) | {"apiKey": token}


def get_instance_key_info(instance_name: str, reveal: bool = False) -> dict[str, Any]:
    with _LOCK:
        store = _read_store_unlocked()
        record = store["instances"].get(instance_name)
    if not isinstance(record, dict):
        return {
            "instanceId": instance_name,
            "createdAt": None,
            "lastUsedAt": None,
            "enabled": False,
            "hasApiKey": False,
            "maskedApiKey": None,
            "canRevealApiKey": False,
        }
    payload = {
        "instanceId": str(record.get("instanceId") or instance_name),
        "createdAt": record.get("createdAt"),
        "lastUsedAt": record.get("lastUsedAt"),
        "enabled": bool(record.get("enabled", False)),
        "hasApiKey": bool(record.get("apiKeyHash")),
        "maskedApiKey": None,
    }
    prefix = str(record.get("apiKeyPrefix") or "").strip()
    if prefix and payload["hasApiKey"]:
        payload["maskedApiKey"] = f"{prefix}...****"
    ciphertext = record.get("apiKeyCiphertext")
    payload["canRevealApiKey"] = isinstance(ciphertext, str) and bool(ciphertext)
    if reveal:
        payload["apiKey"] = _decrypt_token(ciphertext)
    return payload


def revoke_instance_key(instance_name: str) -> dict[str, Any]:
    with _LOCK:
        store = _read_store_unlocked()
        record = store["instances"].get(instance_name)
        if not isinstance(record, dict):
            # No key yet (the instance was never listed, or it was already deleted). Leave a
            # revoked record anyway: otherwise the next listing would issue a working key for a
            # business that was just shut down. Deleting the instance removes this record, and
            # creating one under the same name replaces it.
            record = {"instanceId": instance_name, "createdAt": _now_iso(), "lastUsedAt": None}
            store["instances"][instance_name] = record
        record["enabled"] = False
        record["apiKeyHash"] = None
        record["apiKeyPrefix"] = None
        record["apiKeyCiphertext"] = None
        _write_store_unlocked(store)
    logger.warning("instance_api_key_revoked", instance=instance_name)
    return get_instance_key_info(instance_name, reveal=False)


def delete_instance_key_record(instance_name: str) -> bool:
    with _LOCK:
        store = _read_store_unlocked()
        if instance_name in store["instances"]:
            del store["instances"][instance_name]
            _write_store_unlocked(store)
            logger.info("instance_api_key_deleted_with_instance", instance=instance_name)
            return True
    return False


def authenticate_instance_token(token: str) -> dict[str, Any] | None:
    token_clean = str(token or "").strip()
    if not token_clean:
        return None
    token_hash = _hash_token(token_clean)
    now = _now_iso()
    with _LOCK:
        store = _read_store_unlocked()
        for instance_name, record in store["instances"].items():
            if not isinstance(record, dict):
                continue
            if not record.get("enabled"):
                continue
            if str(record.get("apiKeyHash") or "") != token_hash:
                continue
            record["lastUsedAt"] = now
            _write_store_unlocked(store)
            return {
                "instance": str(instance_name),
                "instanceId": str(record.get("instanceId") or instance_name),
                "maskedApiKey": _masked(token_clean),
            }
    return None
