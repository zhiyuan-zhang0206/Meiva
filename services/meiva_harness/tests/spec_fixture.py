"""Shared Meiva Harness launch-spec fixture for package tests."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast
from uuid import UUID

from pydantic import JsonValue

from base.config.environment_read import environment_field_reader
from base.host.env.config_lite_table import FIELD_DOMAINS, SENSITIVE_FIELDS
from services.meiva_harness.launch_spec import HarnessLaunchSpec

MODEL = "claude-haiku-4-5-20251001"
AGENT = UUID("01900000-0000-7000-8000-000000000001")
THREAD = 42


def _json_value(value: object) -> JsonValue:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, tuple | list):
        return [_json_value(item) for item in cast(Sequence[object], value)]
    if isinstance(value, Mapping):
        items = cast(Mapping[object, object], value)
        return {str(key): _json_value(item) for key, item in items.items()}
    raise TypeError(f"unsupported setting value type {type(value).__name__}")


def default_settings(*, llm_override: str = "") -> dict[str, JsonValue]:
    reader = environment_field_reader({})
    settings = {
        name: _json_value(reader(domain, name))
        for name, domain in FIELD_DOMAINS.items()
        if name not in SENSITIVE_FIELDS
    }
    settings["llm_model"] = MODEL
    settings["sdk_disable"] = [
        "files",
        "mcps",
        "schedules",
        "understand",
        "agents.spawn",
        "agents.spawn_impl",
        "self.attach",
        "self.compact",
    ]
    settings["reasoning_effort"] = ""
    settings["llm_override"] = llm_override
    return settings


def make_launch_spec(
    root: Path,
    *,
    llm_override: str = "",
    model_unavailable_reason: str | None = None,
) -> HarnessLaunchSpec:
    root = root.resolve()
    home = root / "home"
    workspace = root / "workspace"
    home.mkdir(parents=True, exist_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)
    database = home / "state" / "agents" / str(AGENT) / "meiva_harness.db"
    database.parent.mkdir(parents=True, exist_ok=True)
    key_file = home / "model-key"
    if model_unavailable_reason is None:
        _ = key_file.write_text("test-model-key", encoding="ascii")
        key_file.chmod(0o600)
        key = str(key_file)
    else:
        key = None
    spec: dict[str, object] = {
        "version": 1,
        "agent": str(AGENT),
        "thread_id": THREAD,
        "workspace": str(workspace),
        "meiva_home": str(home),
        "database": str(database),
        "executable": str(Path(sys.executable).resolve()),
        "node": "mini",
        "darwin": False,
        "environment": {
            "HOME": str(home),
            "MEIVA_HOME": str(home),
            "PATH": os.environ.get("PATH", os.defpath),
            "TZ": "UTC",
        },
        "settings": default_settings(llm_override=llm_override),
        "model": MODEL,
        "model_key_file": key,
        "model_unavailable_reason": model_unavailable_reason,
        "llm_override": llm_override,
        "host_sdk_socket": None,
        "sdk_disable": [],
    }
    return HarnessLaunchSpec.model_validate_json(json.dumps(spec))


__all__ = [
    "AGENT",
    "MODEL",
    "THREAD",
    "default_settings",
    "make_launch_spec",
]
