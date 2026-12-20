import base64
import binascii
from collections.abc import Mapping
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from polarsen import env

__all__ = (
    "InvalidToken",
    "decrypt_api_keys",
    "decrypt_secret",
    "encrypt_api_keys",
    "encrypt_secret",
    "get_fernet",
    "is_fernet_token",
    "rotate_api_keys",
    "rotate_secret",
)

_FERNET_VERSION = 0x80
_FERNET_OVERHEAD = 1 + 8 + 16 + 32  # version + timestamp + IV + HMAC
_FERNET_MIN_BYTES = _FERNET_OVERHEAD + 16  # at least one AES-128-CBC block


@lru_cache(maxsize=4)
def _build_fernet(raw_keys: str) -> MultiFernet:
    keys = [k.strip() for k in raw_keys.split(",") if k.strip()]
    if not keys:
        raise ValueError("POLARSEN_KMS_KEY must contain at least one Fernet key")
    return MultiFernet([Fernet(k.encode("utf-8")) for k in keys])


def get_fernet() -> MultiFernet:
    """Build and cache a MultiFernet from comma-separated POLARSEN_KMS_KEY values."""
    return _build_fernet(env.get_kms_key())


def is_fernet_token(value: str) -> bool:
    """Return whether value matches the structural layout of a Fernet token."""
    if len(value) < 100 or len(value) % 4 != 0 or not value.isascii():
        return False
    try:
        raw = base64.urlsafe_b64decode(value)
    except (binascii.Error, ValueError):
        return False
    if base64.urlsafe_b64encode(raw).decode("ascii") != value:
        return False
    return len(raw) >= _FERNET_MIN_BYTES and (len(raw) - _FERNET_OVERHEAD) % 16 == 0 and raw[0] == _FERNET_VERSION


def encrypt_secret(value: str) -> str:
    """Encrypt a non-empty secret with the primary KMS key; empty strings pass through unchanged."""
    if not value:
        return ""
    return get_fernet().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_secret(value: str) -> str:
    """Decrypt a Fernet token, passing legacy plaintext through while raising on invalid tokens."""
    if not value or not is_fernet_token(value):
        return value
    return get_fernet().decrypt(value.encode("ascii")).decode("utf-8")


def rotate_secret(value: str) -> str:
    """Re-encrypt a Fernet token (or encrypt legacy plaintext) under the primary KMS key."""
    if not value:
        return ""
    if is_fernet_token(value):
        return get_fernet().rotate(value.encode("ascii")).decode("ascii")
    return encrypt_secret(value)


def encrypt_api_keys[K: str](api_keys: Mapping[K, str] | None) -> dict[K, str] | None:
    """Encrypt non-blank values in an api_keys mapping; blank values become empty strings."""
    if api_keys is None:
        return None
    return {k: encrypt_secret(v) if v.strip() else "" for k, v in api_keys.items()}


def decrypt_api_keys[K: str](api_keys: Mapping[K, str] | None) -> dict[K, str] | None:
    """Decrypt values in an api_keys mapping."""
    if api_keys is None:
        return None
    return {k: decrypt_secret(v) for k, v in api_keys.items()}


def rotate_api_keys[K: str](api_keys: Mapping[K, str] | None) -> dict[K, str] | None:
    """Rotate or encrypt every non-blank value in an api_keys mapping under the primary KMS key."""
    if api_keys is None:
        return None
    return {k: rotate_secret(v) if v.strip() else "" for k, v in api_keys.items()}
