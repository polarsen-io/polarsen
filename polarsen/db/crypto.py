import base64
import binascii
from collections.abc import Mapping
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from polarsen import env

__all__ = (
    "ENC_PREFIX",
    "InvalidToken",
    "decrypt_api_keys",
    "decrypt_secret",
    "encrypt_api_keys",
    "encrypt_secret",
    "get_fernet",
    "is_encrypted",
    "is_fernet_token",
    "rotate_api_keys",
    "rotate_secret",
)

ENC_PREFIX = "enc:v1:"
_FERNET_KEY_LEN = 44  # 32 raw bytes encoded as canonical urlsafe base64 with '=' padding
_FERNET_VERSION = 0x80
_FERNET_OVERHEAD = 1 + 8 + 16 + 32  # version + timestamp + IV + HMAC
_FERNET_MIN_BYTES = _FERNET_OVERHEAD + 16  # at least one AES-128-CBC block


def _validate_fernet_key(key: str) -> Fernet:
    """Validate a single canonical 44-char urlsafe base64 Fernet key strictly."""
    if len(key) != _FERNET_KEY_LEN or not key.isascii():
        raise ValueError("Each POLARSEN_KMS_KEY entry must be a 44-char urlsafe base64 Fernet key")
    try:
        raw = base64.urlsafe_b64decode(key)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Invalid base64 in POLARSEN_KMS_KEY entry") from exc
    if len(raw) != 32 or base64.urlsafe_b64encode(raw).decode("ascii") != key:
        raise ValueError("Each POLARSEN_KMS_KEY entry must decode to 32 canonical base64 bytes")
    return Fernet(key.encode("ascii"))


@lru_cache(maxsize=4)
def _build_fernet(raw_keys: str) -> MultiFernet:
    entries = [part.strip() for part in raw_keys.split(",")]
    if not entries or any(not entry for entry in entries):
        raise ValueError("POLARSEN_KMS_KEY must not contain empty comma-separated entries")
    return MultiFernet([_validate_fernet_key(entry) for entry in entries])


def get_fernet() -> MultiFernet:
    """Build and cache a MultiFernet from comma-separated POLARSEN_KMS_KEY values."""
    return _build_fernet(env.get_kms_key())


def is_fernet_token(value: str) -> bool:
    """Return whether value matches the structural layout of a bare Fernet token."""
    if len(value) < 100 or len(value) % 4 != 0 or not value.isascii():
        return False
    try:
        raw = base64.urlsafe_b64decode(value)
    except (binascii.Error, ValueError):
        return False
    if base64.urlsafe_b64encode(raw).decode("ascii") != value:
        return False
    return len(raw) >= _FERNET_MIN_BYTES and (len(raw) - _FERNET_OVERHEAD) % 16 == 0 and raw[0] == _FERNET_VERSION


def is_encrypted(value: str) -> bool:
    """Return whether value carries the encrypted storage marker or a bare Fernet token."""
    return value.startswith(ENC_PREFIX) or is_fernet_token(value)


def _check_secret_chars(value: str) -> None:
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise ValueError("API key must not contain control characters")


def encrypt_secret(value: str) -> str:
    """Encrypt a non-empty secret with the primary KMS key; valid marked tokens stay single-encrypted."""
    if not value:
        return ""
    if value.startswith(ENC_PREFIX):
        # Guard against mixed-version rolling deploys echoing ciphertext back into POST /users.
        token = value.removeprefix(ENC_PREFIX)
        if not token.isascii():
            raise InvalidToken
        get_fernet().decrypt(token.encode("ascii"))
        return value
    _check_secret_chars(value)
    token = get_fernet().encrypt(value.encode("utf-8")).decode("ascii")
    return f"{ENC_PREFIX}{token}"


def decrypt_secret(value: str) -> str:
    """Decrypt a marked or bare Fernet token, passing legacy plaintext through while raising on invalid tokens."""
    if not value:
        return ""
    if value.startswith(ENC_PREFIX):
        token = value.removeprefix(ENC_PREFIX)
        if not token.isascii():
            raise InvalidToken
        return get_fernet().decrypt(token.encode("ascii")).decode("utf-8")
    if is_fernet_token(value):
        return get_fernet().decrypt(value.encode("ascii")).decode("utf-8")
    return value


def rotate_secret(value: str) -> str:
    """Re-encrypt an encrypted token (or encrypt legacy plaintext) under the primary KMS key."""
    if not value:
        return ""
    if value.startswith(ENC_PREFIX):
        token = value.removeprefix(ENC_PREFIX)
        if not token.isascii():
            raise InvalidToken
        rotated = get_fernet().rotate(token.encode("ascii")).decode("ascii")
        return f"{ENC_PREFIX}{rotated}"
    if is_fernet_token(value):
        rotated = get_fernet().rotate(value.encode("ascii")).decode("ascii")
        return f"{ENC_PREFIX}{rotated}"
    return encrypt_secret(value)


def encrypt_api_keys[K: str](api_keys: Mapping[K, str] | None) -> dict[K, str] | None:
    """Encrypt non-blank values in an api_keys mapping; blank values become empty strings."""
    if api_keys is None:
        return None
    return {k: encrypt_secret(stripped) if (stripped := v.strip()) else "" for k, v in api_keys.items()}


def decrypt_api_keys[K: str](api_keys: Mapping[K, str] | None) -> dict[K, str] | None:
    """Decrypt values in an api_keys mapping."""
    if api_keys is None:
        return None
    return {k: decrypt_secret(v) for k, v in api_keys.items()}


def rotate_api_keys[K: str](api_keys: Mapping[K, str] | None) -> dict[K, str] | None:
    """Rotate or encrypt every non-blank value in an api_keys mapping under the primary KMS key."""
    if api_keys is None:
        return None
    return {k: rotate_secret(stripped) if (stripped := v.strip()) else "" for k, v in api_keys.items()}
