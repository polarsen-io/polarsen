from contextlib import nullcontext
import os
import subprocess
import sys
from pathlib import Path

import pytest

from polarsen import env

ROOT = Path(__file__).resolve().parents[1]

CREDENTIALS = (
    ("PG_PASSWORD", "get_pg_password"),
    ("S3_ACCESS_KEY_ID", "get_s3_access_key_id"),
    ("S3_SECRET_ACCESS_KEY", "get_s3_secret_access_key"),
    ("INTERNAL_API_TOKEN", "get_internal_api_token"),
    ("POLARSEN_KMS_KEY", "get_kms_key"),
)


def test_lazy_imports_without_credentials():
    """Importing env, crypto, CLI, and listener modules must not require runtime secrets (#14, #22)."""
    clean_env = {k: v for k, v in os.environ.items() if k not in {var for var, _ in CREDENTIALS}}
    result = subprocess.run(
        [sys.executable, "-c", "import polarsen.env, polarsen.db.crypto, polarsen.cli.db, polarsen.cli.listener"],
        cwd=ROOT,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "variable,getter,value,ctx",
    [pytest.param(var, fn, "explicit-value", nullcontext(), id=f"{var}-set") for var, fn in CREDENTIALS]
    + [
        pytest.param(
            var,
            fn,
            None,
            pytest.raises(RuntimeError, match=f"{var} environment variable must be set"),
            id=f"{var}-missing",
        )
        for var, fn in CREDENTIALS
    ],
)
def test_credential_getters(monkeypatch: pytest.MonkeyPatch, variable: str, getter: str, value: str | None, ctx):
    if value is None:
        monkeypatch.delenv(variable, raising=False)
    else:
        monkeypatch.setenv(variable, value)
    with ctx:
        assert getattr(env, getter)() == value


@pytest.mark.parametrize(
    "env_vars,expected,ctx",
    [
        pytest.param(
            {"PG_DSN": "postgres://u:p@db:5432/polarsen"},
            "postgres://u:p@db:5432/polarsen",
            nullcontext(),
            id="explicit-dsn",
        ),
        pytest.param(
            {
                "PG_USER": "user@example.com",
                "PG_PASSWORD": "p@ss/w:rd#1?",
                "PG_HOST": "localhost",
                "PG_DATABASE": "polarsen",
            },
            "postgres://user%40example.com:p%40ss%2Fw%3Ard%231%3F@localhost:5432/polarsen",
            nullcontext(),
            id="encodes-special-chars",
        ),
        pytest.param(
            {},
            None,
            pytest.raises(RuntimeError, match="PG_PASSWORD environment variable must be set"),
            id="missing-password",
        ),
    ],
)
def test_get_pg_dsn(monkeypatch: pytest.MonkeyPatch, env_vars: dict[str, str], expected: str | None, ctx):
    for key in ("PG_DSN", "PG_PASSWORD", "PG_USER", "PG_HOST", "PG_DATABASE"):
        monkeypatch.delenv(key, raising=False)
    for key, val in env_vars.items():
        monkeypatch.setenv(key, val)
    with ctx:
        assert env.get_pg_dsn() == expected
