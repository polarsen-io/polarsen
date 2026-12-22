import os
from pathlib import Path

__all__ = ("DEFAULT_BASE_URL", "ENV_BASE_URL", "ENV_TOKEN", "config_dir", "resolve_base_url", "token_path")

DEFAULT_BASE_URL = "https://api.polarsen.io"
ENV_BASE_URL = "POLARSEN_BASE_URL"
ENV_TOKEN = "POLARSEN_TOKEN"


def config_dir() -> Path:
    """Return the XDG config directory for Polarsen CLI credentials."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    root = Path(xdg) if xdg else Path.home() / ".config"
    return root / "polarsen"


def token_path() -> Path:
    """Return the path to the stored PAT credentials file."""
    return config_dir() / "token.json"


def resolve_base_url(explicit: str | None = None, stored: str | None = None) -> str:
    """Resolve the Polarsen API base URL with CLI flag > env > stored > default precedence."""
    raw = explicit or os.environ.get(ENV_BASE_URL) or stored or DEFAULT_BASE_URL
    return raw.rstrip("/")
