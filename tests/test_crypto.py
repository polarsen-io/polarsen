from contextlib import nullcontext

from cryptography.fernet import Fernet
import pytest

from polarsen.db.crypto import (
    ENC_PREFIX,
    InvalidToken,
    decrypt_api_keys,
    decrypt_secret,
    encrypt_api_keys,
    encrypt_secret,
    get_fernet,
    is_encrypted,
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
        pytest.param(",,", pytest.raises(ValueError, match="empty"), id="commas-only"),
        pytest.param(f",{KEY_A}", pytest.raises(ValueError, match="empty"), id="leading-comma"),
        pytest.param(f"{KEY_A},", pytest.raises(ValueError, match="empty"), id="trailing-comma"),
        pytest.param(f"{KEY_A}{KEY_B}", pytest.raises(ValueError), id="concatenated-without-comma"),
        pytest.param(f"{KEY_A}!", pytest.raises(ValueError), id="trailing-garbage"),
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
    "write_key,read_key,plaintext,transform,ctx",
    [
        pytest.param(KEY_A, KEY_A, "sk-test-secret", "encrypt", nullcontext(), id="roundtrip"),
        pytest.param(KEY_A, KEY_A, "", "encrypt", nullcontext(), id="empty-string-not-encrypted"),
        pytest.param(KEY_A, KEY_A, "sk-legacy-plaintext", "plain", nullcontext(), id="legacy-plaintext-passthrough"),
        pytest.param(KEY_A, f"{KEY_B},{KEY_A}", "sk-rotated", "encrypt", nullcontext(), id="multi-key-decrypt-old"),
        pytest.param(KEY_A, KEY_B, "sk-wrong-key", "encrypt", pytest.raises(InvalidToken), id="wrong-key-raises"),
        pytest.param(
            KEY_A, KEY_A, "sk-corrupted", "truncate", pytest.raises(InvalidToken), id="truncated-marked-token-raises"
        ),
        pytest.param(KEY_A, KEY_A, "sk-bare", "bare", nullcontext(), id="bare-fernet-token-backward-compat"),
    ],
)
def test_secret_encrypt_decrypt(
    monkeypatch: pytest.MonkeyPatch,
    write_key: str,
    read_key: str,
    plaintext: str,
    transform: str,
    ctx,
):
    monkeypatch.setenv("POLARSEN_KMS_KEY", write_key)
    if transform == "encrypt":
        stored = encrypt_secret(plaintext)
        if plaintext:
            assert stored.startswith(ENC_PREFIX)
            assert stored != plaintext
            assert is_encrypted(stored)
        else:
            assert stored == ""
    elif transform == "truncate":
        stored = encrypt_secret(plaintext)[:-1]
    elif transform == "bare":
        stored = Fernet(write_key.encode("ascii")).encrypt(plaintext.encode("utf-8")).decode("ascii")
    else:
        stored = plaintext

    monkeypatch.setenv("POLARSEN_KMS_KEY", read_key)
    with ctx:
        assert decrypt_secret(stored) == plaintext


def test_encrypt_secret_guards_against_double_encryption_and_control_chars(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("POLARSEN_KMS_KEY", KEY_A)
    encrypted = encrypt_secret("sk-once")
    # Re-encrypting a valid marked token is idempotent (rolling-deploy guard)
    assert encrypt_secret(encrypted) == encrypted
    assert decrypt_secret(encrypt_secret(encrypted)) == "sk-once"

    with pytest.raises(InvalidToken):
        encrypt_secret(encrypted[:-1])
    with pytest.raises(ValueError, match="control characters"):
        encrypt_secret("sk-bad\nkey")


def test_rotate_secret_reencrypts_and_rejects_corrupted(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("POLARSEN_KMS_KEY", KEY_A)
    old_token = encrypt_secret("sk-old")

    monkeypatch.setenv("POLARSEN_KMS_KEY", f"{KEY_B},{KEY_A}")
    rotated_token = rotate_secret(old_token)
    encrypted_legacy = rotate_secret("sk-legacy")

    with pytest.raises(InvalidToken):
        rotate_secret(old_token[:-1])

    monkeypatch.setenv("POLARSEN_KMS_KEY", KEY_B)
    assert rotated_token.startswith(ENC_PREFIX)
    assert encrypted_legacy.startswith(ENC_PREFIX)
    assert decrypt_secret(rotated_token) == "sk-old"
    assert decrypt_secret(encrypted_legacy) == "sk-legacy"
    assert rotate_secret("") == ""


@pytest.mark.parametrize(
    "api_keys,expected_decrypted",
    [
        pytest.param(None, None, id="none"),
        pytest.param(
            {"openai": " sk-123\n", "gemini": "   ", "mistral": ""},
            {"openai": "sk-123", "gemini": "", "mistral": ""},
            id="strips-whitespace-and-blanks",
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
        assert encrypted["openai"].startswith(ENC_PREFIX)
        assert encrypted["gemini"] == ""
        assert encrypted["mistral"] == ""
    assert decrypt_api_keys(encrypted) == expected_decrypted
