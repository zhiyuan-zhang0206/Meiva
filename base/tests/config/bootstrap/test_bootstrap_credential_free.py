from __future__ import annotations

from pathlib import Path

from base import config
from base.config.service_read import ConfigAuthority
from base.log.tests.log_records import loguru_records as loguru_records

_RUNNER_PW = "runner-secret-token"
_DB_URL = "postgresql://meiva@127.0.0.1:5433/meiva"


def _pg_url(pw: str, *, host: str) -> str:
    return f"postgresql://meiva:{pw}@{host}/meiva"


def _write_gateway_env(tmp_path: Path, runner_pw: str | None = None, db_url: str = _DB_URL) -> None:
    lines = [
        f"MEIVA_DB_URL={db_url}",
        "MEIVA_REDIS_ADMIN_PASSWORD=redis-admin-only",
        "MEIVA_REDIS_PASSWORD=redis-runtime-only",
    ]
    if runner_pw is not None:
        lines.append(f"MEIVA_RUNNER_DB_PASSWORD={runner_pw}")
    (tmp_path / ".env").write_text("\n".join(lines) + "\n")


def _served(tmp_path: Path) -> dict[str, str]:
    authority = ConfigAuthority(config.settings, config.settings, tmp_path / ".env")
    return config.bootstrap_config_values(authority, provider_key_envs=(), plugin_cluster_config="")
