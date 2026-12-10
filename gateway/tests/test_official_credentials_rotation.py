"""Rotating the at-rest key of WhatsApp Oficial and provider credentials."""
import os
import stat
from types import SimpleNamespace

import pytest

from app.services.credential_manager import CredentialManager, ProviderAccountReference

ACCOUNT = ProviderAccountReference(provider_id="meta", channel_type="instagram", provider_account_id="1784")


def _use(monkeypatch, tmp_path, *, current="", previous="", gateway="gateway-key", provider="", provider_previous="", environment="development"):
    settings = SimpleNamespace(
        official_credentials_path=str(tmp_path / "credentials.json"),
        official_credentials_encryption_key=current,
        official_credentials_previous_encryption_key=previous,
        provider_credentials_encryption_key=provider,
        provider_credentials_previous_encryption_key=provider_previous,
        gateway_api_key=gateway,
        environment=environment,
    )
    monkeypatch.setattr("app.services.credential_manager.get_settings", lambda: settings)


def _official(manager):
    manager.upsert_official_credentials(
        instance_name="one", access_token="meta-token", phone_number_id="111",
        business_account_id="222", source="test",
    )
    return manager.get_or_create_registration_pin("one", "123456")


def test_official_credentials_written_with_previous_key_are_reencrypted(monkeypatch, tmp_path) -> None:
    _use(monkeypatch, tmp_path, current="old-key")
    _official(CredentialManager())

    _use(monkeypatch, tmp_path, current="new-key", previous="old-key")
    assert CredentialManager().get_official_access_token("one") == "meta-token"
    assert CredentialManager().reencrypt_stored_credentials() == {"migrated": 2, "unreadable": 0}
    rotated = (tmp_path / "credentials.json").read_bytes()
    assert CredentialManager().reencrypt_stored_credentials() == {"migrated": 0, "unreadable": 0}
    assert (tmp_path / "credentials.json").read_bytes() == rotated

    _use(monkeypatch, tmp_path, current="new-key")
    manager = CredentialManager()
    assert manager.get_official_access_token("one") == "meta-token"
    assert manager.get_or_create_registration_pin("one") == "123456"
    assert b"meta-token" not in rotated


def test_without_the_previous_key_official_credentials_fail_as_before(monkeypatch, tmp_path) -> None:
    _use(monkeypatch, tmp_path, current="old-key")
    _official(CredentialManager())

    _use(monkeypatch, tmp_path, current="new-key")
    with pytest.raises(RuntimeError, match="No se pudo descifrar"):
        CredentialManager().get_official_access_token("one")


def test_unreadable_values_are_kept_and_counted(monkeypatch, tmp_path) -> None:
    _use(monkeypatch, tmp_path, current="unknown-key")
    _official(CredentialManager())
    before = (tmp_path / "credentials.json").read_bytes()

    _use(monkeypatch, tmp_path, current="new-key", previous="old-key")
    assert CredentialManager().reencrypt_stored_credentials() == {"migrated": 0, "unreadable": 2}
    assert (tmp_path / "credentials.json").read_bytes() == before


def test_previous_key_never_becomes_the_encrypting_key(monkeypatch, tmp_path) -> None:
    _use(monkeypatch, tmp_path, current="old-key")
    _official(CredentialManager())

    _use(monkeypatch, tmp_path, previous="old-key", gateway="gateway-key")
    assert CredentialManager().reencrypt_stored_credentials()["migrated"] == 2
    _use(monkeypatch, tmp_path, gateway="gateway-key")
    assert CredentialManager().get_official_access_token("one") == "meta-token"

    _use(monkeypatch, tmp_path, previous="old-key", gateway="  ")
    with pytest.raises(RuntimeError, match="No hay clave configurada"):
        CredentialManager().upsert_official_credentials(
            instance_name="two", access_token="t", phone_number_id="3", business_account_id="4", source="test",
        )
    with pytest.raises(RuntimeError, match="No hay clave configurada"):
        CredentialManager().get_official_access_token("one")


def test_provider_misconfiguration_does_not_stop_official_rotation(monkeypatch, tmp_path) -> None:
    """Production without a provider key: provider values are counted, official ones still move."""
    _use(monkeypatch, tmp_path, current="old-key")
    manager = CredentialManager()
    _official(manager)
    manager.upsert_provider_credentials(account=ACCOUNT, access_token="ig-token", access_token_ref="ref", source="test")

    _use(monkeypatch, tmp_path, current="new-key", previous="old-key", environment="production")
    assert CredentialManager().reencrypt_stored_credentials() == {"migrated": 2, "unreadable": 1}
    _use(monkeypatch, tmp_path, current="new-key", environment="production")
    assert CredentialManager().get_official_access_token("one") == "meta-token"


def test_store_is_private_and_leaves_no_temporary_file(monkeypatch, tmp_path) -> None:
    _use(monkeypatch, tmp_path, current="old-key")
    _official(CredentialManager())
    assert sorted(path.name for path in tmp_path.iterdir()) == ["credentials.json"]
    if os.name == "posix":
        assert stat.S_IMODE((tmp_path / "credentials.json").stat().st_mode) == 0o600


def test_provider_credentials_with_a_dedicated_key_are_untouched(monkeypatch, tmp_path) -> None:
    _use(monkeypatch, tmp_path, current="old-key", provider="provider-key", environment="production")
    CredentialManager().upsert_provider_credentials(account=ACCOUNT, access_token="ig-token", access_token_ref="ref", source="test")
    before = (tmp_path / "credentials.json").read_bytes()

    _use(monkeypatch, tmp_path, current="new-key", previous="old-key", provider="provider-key", environment="production")
    assert CredentialManager().reencrypt_stored_credentials() == {"migrated": 0, "unreadable": 0}
    assert (tmp_path / "credentials.json").read_bytes() == before
    assert CredentialManager().get_provider_access_token(ACCOUNT) == "ig-token"


def test_provider_credentials_on_the_official_fallback_follow_the_rotation(monkeypatch, tmp_path) -> None:
    """Outside production, provider tokens without their own key use the official key."""
    _use(monkeypatch, tmp_path, current="old-key")
    CredentialManager().upsert_provider_credentials(account=ACCOUNT, access_token="ig-token", access_token_ref="ref", source="test")

    _use(monkeypatch, tmp_path, current="new-key", previous="old-key")
    assert CredentialManager().reencrypt_stored_credentials() == {"migrated": 1, "unreadable": 0}

    _use(monkeypatch, tmp_path, current="new-key")
    assert CredentialManager().get_provider_access_token(ACCOUNT) == "ig-token"


def test_gateway_key_opens_nothing_once_there_is_a_dedicated_key(monkeypatch, tmp_path) -> None:
    _use(monkeypatch, tmp_path, gateway="gateway-key")
    _official(CredentialManager())
    before = (tmp_path / "credentials.json").read_bytes()

    _use(monkeypatch, tmp_path, current="new-key", gateway="gateway-key")
    with pytest.raises(RuntimeError, match="No se pudo descifrar"):
        CredentialManager().get_official_access_token("one")
    assert CredentialManager().reencrypt_stored_credentials() == {"migrated": 0, "unreadable": 2}
    assert (tmp_path / "credentials.json").read_bytes() == before

    # The supported way out of the Gateway key: configure it as the previous one.
    _use(monkeypatch, tmp_path, current="new-key", previous="gateway-key", gateway="gateway-key")
    assert CredentialManager().reencrypt_stored_credentials() == {"migrated": 2, "unreadable": 0}
    _use(monkeypatch, tmp_path, current="new-key", gateway="gateway-key")
    assert CredentialManager().get_official_access_token("one") == "meta-token"


def test_provider_credentials_written_with_previous_key_are_reencrypted(monkeypatch, tmp_path) -> None:
    _use(monkeypatch, tmp_path, current="official", provider="old-provider", environment="production")
    _official(CredentialManager())
    CredentialManager().upsert_provider_credentials(account=ACCOUNT, access_token="ig-token", access_token_ref="ref", source="test")

    _use(monkeypatch, tmp_path, current="official", provider="new-provider", provider_previous="old-provider", environment="production")
    assert CredentialManager().get_provider_access_token(ACCOUNT) == "ig-token"
    assert CredentialManager().reencrypt_stored_credentials() == {"migrated": 1, "unreadable": 0}
    assert CredentialManager().reencrypt_stored_credentials() == {"migrated": 0, "unreadable": 0}

    _use(monkeypatch, tmp_path, current="official", provider="new-provider", environment="production")
    assert CredentialManager().get_provider_access_token(ACCOUNT) == "ig-token"
    assert CredentialManager().get_official_access_token("one") == "meta-token"


def test_previous_provider_key_alone_does_not_count_as_a_provider_key(monkeypatch, tmp_path) -> None:
    _use(monkeypatch, tmp_path, current="official", provider_previous="old-provider", environment="production")
    with pytest.raises(RuntimeError, match="PROVIDER_CREDENTIALS_ENCRYPTION_KEY"):
        CredentialManager().upsert_provider_credentials(account=ACCOUNT, access_token="ig-token", access_token_ref="ref", source="test")
