"""Rotating the at-rest keys of instance API keys and webhook secrets."""
from types import SimpleNamespace

import pytest

from app.services import instance_auth, instance_webhooks
from app.services.instance_auth import (
    authenticate_instance_token,
    create_or_regenerate_instance_key,
    get_instance_key_info,
    reencrypt_instance_api_keys,
)
from app.services.instance_webhooks import build_auth_headers, create_webhook, list_instance_webhooks, protect_stored_webhook_secrets


def _use(monkeypatch, tmp_path, *, current="", previous="", gateway="gateway-key"):
    settings = SimpleNamespace(
        instance_api_keys_path=str(tmp_path / "keys.json"),
        instance_api_keys_encryption_key=current,
        instance_api_keys_previous_encryption_key=previous,
        instance_webhooks_path=str(tmp_path / "webhooks.json"),
        instance_webhooks_encryption_key=current,
        instance_webhooks_previous_encryption_key=previous,
        gateway_api_key=gateway,
        webhook_dispatch_history_limit=30,
    )
    monkeypatch.setattr(instance_auth, "get_settings", lambda: settings)
    monkeypatch.setattr(instance_webhooks, "get_settings", lambda: settings)


def _hook(name):
    create_webhook(
        name, name="Botly", url="https://bot.example.test/hook", enabled=True,
        auth_type="BEARER", auth_config={"token": f"{name}-secret"}, custom_headers=None,
    )


def test_api_keys_written_with_previous_key_are_reencrypted_with_the_new_one(monkeypatch, tmp_path) -> None:
    _use(monkeypatch, tmp_path, current="old-key")
    token = create_or_regenerate_instance_key("one")["apiKey"]

    _use(monkeypatch, tmp_path, current="new-key", previous="old-key")
    assert get_instance_key_info("one", reveal=True)["apiKey"] == token
    assert reencrypt_instance_api_keys() == {"migrated": 1, "unreadable": 0}
    assert reencrypt_instance_api_keys() == {"migrated": 0, "unreadable": 0}

    _use(monkeypatch, tmp_path, current="new-key")
    assert get_instance_key_info("one", reveal=True)["apiKey"] == token
    assert authenticate_instance_token(token)["instance"] == "one"
    assert token not in (tmp_path / "keys.json").read_text(encoding="utf-8")


def test_unreadable_api_key_record_is_kept_and_counted(monkeypatch, tmp_path) -> None:
    _use(monkeypatch, tmp_path, current="unknown-key")
    token = create_or_regenerate_instance_key("one")["apiKey"]
    before = (tmp_path / "keys.json").read_bytes()

    _use(monkeypatch, tmp_path, current="new-key", previous="old-key")
    assert reencrypt_instance_api_keys() == {"migrated": 0, "unreadable": 1}
    assert (tmp_path / "keys.json").read_bytes() == before
    # Authentication uses the hash, so the instance keeps working.
    assert authenticate_instance_token(token)["instance"] == "one"


def test_previous_key_never_becomes_the_encrypting_key(monkeypatch, tmp_path) -> None:
    """Without a dedicated key the Gateway key encrypts, as before rotation support."""
    _use(monkeypatch, tmp_path, current="old-key")
    token = create_or_regenerate_instance_key("one")["apiKey"]

    _use(monkeypatch, tmp_path, previous="old-key", gateway="gateway-key")
    assert reencrypt_instance_api_keys() == {"migrated": 1, "unreadable": 0}

    _use(monkeypatch, tmp_path, gateway="gateway-key")
    assert get_instance_key_info("one", reveal=True)["apiKey"] == token


def test_webhook_secrets_written_with_previous_key_are_reencrypted_with_the_new_one(monkeypatch, tmp_path) -> None:
    _use(monkeypatch, tmp_path, current="old-key")
    _hook("one")

    _use(monkeypatch, tmp_path, current="new-key", previous="old-key")
    assert protect_stored_webhook_secrets() == 1
    rotated = (tmp_path / "webhooks.json").read_bytes()
    # A later startup has nothing pending and leaves the store alone.
    assert protect_stored_webhook_secrets() == 0
    assert (tmp_path / "webhooks.json").read_bytes() == rotated

    _use(monkeypatch, tmp_path, current="new-key")
    assert protect_stored_webhook_secrets() == 0
    internal = list_instance_webhooks("one", reveal_secrets=True)[0]
    assert build_auth_headers(internal) == {"Authorization": "Bearer one-secret"}
    assert "one-secret" not in (tmp_path / "webhooks.json").read_text(encoding="utf-8")


def test_webhooks_without_the_previous_key_fail_closed_without_rewriting(monkeypatch, tmp_path) -> None:
    """Forgetting the previous key must stop startup, not lose the secrets."""
    _use(monkeypatch, tmp_path, current="old-key")
    _hook("one")
    before = (tmp_path / "webhooks.json").read_bytes()

    _use(monkeypatch, tmp_path, current="new-key")
    with pytest.raises(RuntimeError, match="No se pudo descifrar"):
        protect_stored_webhook_secrets()
    assert (tmp_path / "webhooks.json").read_bytes() == before


def test_without_a_current_key_the_previous_one_does_not_encrypt(monkeypatch, tmp_path) -> None:
    _use(monkeypatch, tmp_path, previous="old-key", gateway="  ")
    with pytest.raises(RuntimeError):
        create_or_regenerate_instance_key("one")
    with pytest.raises(RuntimeError):
        _hook("one")


def test_webhook_previous_key_never_becomes_the_encrypting_key(monkeypatch, tmp_path) -> None:
    _use(monkeypatch, tmp_path, current="old-key")
    _hook("one")

    _use(monkeypatch, tmp_path, previous="old-key", gateway="gateway-key")
    protect_stored_webhook_secrets()

    _use(monkeypatch, tmp_path, gateway="gateway-key")
    internal = list_instance_webhooks("one", reveal_secrets=True)[0]
    assert build_auth_headers(internal) == {"Authorization": "Bearer one-secret"}
