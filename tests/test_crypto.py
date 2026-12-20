from contextlib import nullcontext

from cryptography.fernet import Fernet
import pytest

from polarsen.db.crypto import (
    InvalidToken,
    decrypt_api_keys,
    decrypt_secret,
    encrypt_api_keys,
    encrypt_secret,
    get_fernet,
    is_fernet_token,
    rotate_secret,
)

KEY_A = Fernet.generate_key().decode("ascii")
KEY_B = Fernet.generate_key().decode("ascii")


@pytest.mark.parametrize(
    "raw_key,ctx",
    [
        pytest.param(KEY_A, nullcontext(), id="single-key"),
        pytest.param(f" {KEY_B} , {KEY_A} ", nullcontext(), id="multi-key-with-spaces"),
        pytest.param(None, pytest.raises(RuntimeError, match="POLARSEN_KMS_KEY"), id="missing"),
        pytest.param("   ", pytest.raises(RuntimeError, match="POLARSEN_KMS_KEY"), id="whitespace-only"),
        pytest.param(",,", pytest.raises(ValueError, match="at least one Fernet key"), id="commas-only"),
        pytest.param("not-a-fernet-key", pytest.raises(ValueError), id="malformed"),
    ],
)
def test_get_fernet_config(monkeypatch: pytest.MonkeyPatch, raw_key: str | None, ctx):
    if raw_key is None:
        monkeypatch.delenv("POLARSEN_KMS_KEY", raising=False)
    else:
        monkeypatch.setenv("POLARSEN_KMS_KEY", raw_key)
    with ctx:
        get_fernet()


@pytest.mark.parametrize(
    "write_key,read_key,plaintext,pre_encrypted,ctx",
    [
        pytest.param(KEY_A, KEY_A, "sk-test-secret", True, nullcontext(), id="roundtrip"),
        pytest.param(KEY_A, KEY_A, "", True, nullcontext(), id="empty-string-not-encrypted"),
        pytest.param(KEY_A, KEY_A, "sk-legacy-plaintext", False, nullcontext(), id="legacy-plaintext-passthrough"),
        pytest.param(KEY_A, f"{KEY_B},{KEY_A}", "sk-rotated", True, nullcontext(), id="multi-key-decrypt-old"),
        pytest.param(KEY_A, KEY_B, "sk-wrong-key", True, pytest.raises(InvalidToken), id="wrong-key-raises"),
    ],
)
def test_secret_encrypt_decrypt(
    monkeypatch: pytest.MonkeyPatch,
    write_key: str,
    read_key: str,
    plaintext: str,
    pre_encrypted: bool,
    ctx,
):
    monkeypatch.setenv("POLARSEN_KMS_KEY", write_key)
    stored = encrypt_secret(plaintext) if pre_encrypted else plaintext

    if pre_encrypted and plaintext:
        assert stored != plaintext
        assert is_fernet_token(stored)
    elif not plaintext:
        assert stored == ""

    monkeypatch.setenv("POLARSEN_KMS_KEY", read_key)
    with ctx:
        assert decrypt_secret(stored) == plaintext


def test_rotate_secret_reencrypts_under_primary_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("POLARSEN_KMS_KEY", KEY_A)
    old_token = encrypt_secret("sk-old")

    monkeypatch.setenv("POLARSEN_KMS_KEY", f"{KEY_B},{KEY_A}")
    rotated_token = rotate_secret(old_token)
    encrypted_legacy = rotate_secret("sk-legacy")

    monkeypatch.setenv("POLARSEN_KMS_KEY", KEY_B)
    assert decrypt_secret(rotated_token) == "sk-old"
    assert decrypt_secret(encrypted_legacy) == "sk-legacy"
    assert rotate_secret("") == ""


@pytest.mark.parametrize(
    "api_keys,expected_decrypted",
    [
        pytest.param(None, None, id="none"),
        pytest.param(
            {"openai": "sk-123", "gemini": "   ", "mistral": ""},
            {"openai": "sk-123", "gemini": "", "mistral": ""},
            id="mixed-and-blank-keys",
        ),
    ],
)
def test_api_keys_mapping(
    monkeypatch: pytest.MonkeyPatch,
    api_keys: dict[str, str] | None,
    expected_decrypted: dict[str, str] | None,
):
    monkeypatch.setenv("POLARSEN_KMS_KEY", KEY_A)
    encrypted = encrypt_api_keys(api_keys)
    if encrypted is None:
        assert expected_decrypted is None
    else:
        assert is_fernet_token(encrypted["openai"])
        assert encrypted["gemini"] == ""
        assert encrypted["mistral"] == ""
    assert decrypt_api_keys(encrypted) == expected_decrypted
