import sys
from typing import NoReturn

import msgspec

__all__ = ("emit", "fail")


def emit(payload: object, *, pretty: bool = False) -> None:
    """Write a structured JSON payload to stdout."""
    raw = msgspec.json.encode(payload)
    if pretty:
        raw = msgspec.json.format(raw, indent=2)
    sys.stdout.write(raw.decode("utf-8"))
    sys.stdout.write("\n")
    sys.stdout.flush()


def fail(message: str, *, code: str = "error", exit_code: int = 1) -> NoReturn:
    """Write a structured JSON error payload to stderr and exit non-zero."""
    raw = msgspec.json.encode({"error": message, "code": code})
    sys.stderr.write(raw.decode("utf-8"))
    sys.stderr.write("\n")
    sys.stderr.flush()
    raise SystemExit(exit_code)
