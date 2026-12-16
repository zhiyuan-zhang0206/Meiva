from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from pydantic import BaseModel, TypeAdapter

from base.host.env.registry import health_port_env_aliases

_FIXED_PORTS: Mapping[str, int] = {
    "memory_indexer": 8105,
    "ops": 8113,
    "agent_host": 8114,
}


class _Row(BaseModel):
    port: int
    pidfile: Path
    override: int | None
    legacy_pidfile: Path


# The `MEIVA_<NAME>_HEALTH_PORT` keys of the retired daemons. A home born before their slots left
# the fixed port table still carries them in its `.env`.
_RETIRED_ALIASES = (
    "MEIVA_LABELER_HEALTH_PORT",
    "MEIVA_HEARTBEAT_HEALTH_PORT",
    "MEIVA_DELIVERY_WATCHDOG_HEALTH_PORT",
    "MEIVA_EVENTS_MAINTENANCE_HEALTH_PORT",
    "MEIVA_PG_BACKUP_HEALTH_PORT",
    "MEIVA_TTL_REAPER_HEALTH_PORT",
    "MEIVA_SCHEDULE_MANAGER_HEALTH_PORT",
)


def _rows(
    home: Path, overrides: Mapping[str, int], *, extra_env: Mapping[str, str] | None = None
) -> dict[str, _Row]:
    aliases = health_port_env_aliases()
    result = subprocess.run(
        [sys.executable, "-m", "base.daemon.tests._endpoint_child"],
        env={
            "PATH": os.defpath,
            "MEIVA_HOME": str(home),
            "MEIVA_CONFIG_FETCH": "skip",
            **(extra_env or {}),
            **{aliases[name]: str(port) for name, port in overrides.items()},
        },
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    rows = TypeAdapter(dict[str, _Row]).validate_json(result.stdout)
    assert set(rows) == set(_FIXED_PORTS)
    for name, row in rows.items():
        assert row.port == (_FIXED_PORTS[name] if row.override is None else row.override), name
        assert row.pidfile == row.legacy_pidfile, name
    return rows


def test_the_table_names_exactly_the_daemons_with_a_registered_port() -> None:
    assert set(health_port_env_aliases()) == set(_FIXED_PORTS)


def test_default_settings_give_the_fixed_ports_and_run_dir_pidfiles(tmp_path: Path) -> None:
    rows = _rows(tmp_path, {})
    assert {name: row.port for name, row in rows.items()} == _FIXED_PORTS


def test_overridden_settings_give_the_override_in_every_row(tmp_path: Path) -> None:
    overrides = {name: 19000 + index for index, name in enumerate(sorted(_FIXED_PORTS))}
    rows = _rows(tmp_path, overrides)
    assert {name: row.port for name, row in rows.items()} == overrides


def test_a_partial_override_moves_only_the_overridden_rows(tmp_path: Path) -> None:
    rows = _rows(tmp_path, {"ops": 18113, "agent_host": 18114})
    assert {name: row.port for name, row in rows.items()} == {
        **_FIXED_PORTS,
        "ops": 18113,
        "agent_host": 18114,
    }


def test_pidfiles_follow_the_home(tmp_path: Path) -> None:
    rows = _rows(tmp_path, {})
    assert {name: row.pidfile for name, row in rows.items()} == {
        name: tmp_path / "run" / f"{name}.pid" for name in _FIXED_PORTS
    }


def test_retired_health_port_keys_are_ignored_at_startup(tmp_path: Path) -> None:
    # Junk values a live port field would reject prove the boot reads none of them, from the
    # home's `.env` or from the process environment.
    _ = (tmp_path / ".env").write_text("".join(f"{key}=not-a-port\n" for key in _RETIRED_ALIASES))
    rows = _rows(tmp_path, {}, extra_env=dict.fromkeys(_RETIRED_ALIASES, "not-a-port"))
    assert {name: row.port for name, row in rows.items()} == _FIXED_PORTS
    assert not set(_RETIRED_ALIASES) & set(health_port_env_aliases().values())
