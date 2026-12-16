from __future__ import annotations

import os
import plistlib
from collections.abc import Mapping, Sequence
from pathlib import Path

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

from .config import DEFAULT_EXTRA_PATH
from .contracts import validate_node_name, validate_release_id

LEGACY_STAGING_MARKERS: tuple[str, ...] = (".codex/staging", ".meiva-cutover-")
DEPLOY_PLIST_PREFIX: str = "io.meiva.deploy."
_DISALLOWED_STAGING_SEGMENTS: frozenset[str] = frozenset(
    {
        "cumulative-roll",
        "live-cutover",
        "node-home",
        "releases",
        "source",
        "source-deltas",
        "web",
    }
)


def host_plist_label(node_name: str) -> str:
    return f"io.meiva.host.{validate_node_name(node_name)}"


def web_plist_label(node_name: str) -> str:
    return f"io.meiva.web.{validate_node_name(node_name)}"


def deploy_plist_label(node_name: str, release_id: str) -> str:
    return f"{DEPLOY_PLIST_PREFIX}{validate_node_name(node_name)}.{validate_release_id(release_id)}"


def _iter_plist_strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if is_object_list(value):
        items: list[str] = []
        for entry in value:
            items.extend(_iter_plist_strings(entry))
        return items
    if is_object_dict(value):
        items = []
        for key, entry in value.items():
            if isinstance(key, str):
                items.append(key)
            items.extend(_iter_plist_strings(entry))
        return items
    return []


def _normalize_executable_path(executable: Path) -> Path:
    """Resolve parent directories while preserving the executable symlink (e.g. .venv/bin/python)."""
    return executable.parent.resolve() / executable.name


def _is_allowed_toolchain_path(candidate: str) -> bool:
    if ".meiva-cutover-" in candidate:
        return False
    parts = Path(os.path.normpath(candidate)).parts
    for idx in range(len(parts) - 1):
        if parts[idx] == ".codex" and parts[idx + 1] == "staging":
            tail = parts[idx + 2 :]
            return (
                "toolchain" in tail
                and ".codex" not in tail
                and not any(seg in _DISALLOWED_STAGING_SEGMENTS for seg in tail)
            )
    return False


def _is_within_allowed_roots(candidate: str, allowed_roots: Sequence[Path]) -> bool:
    if not allowed_roots or ".codex/staging" in candidate:
        return False
    norm_path = Path(os.path.normpath(candidate))
    if not norm_path.is_absolute():
        return False
    if any(seg in {"source-deltas", "cumulative-roll"} for seg in norm_path.parts):
        return False
    resolved_candidate = _normalize_executable_path(norm_path)
    return any(resolved_candidate.is_relative_to(root.resolve()) for root in allowed_roots)


def _is_clean_staging_candidate(candidate: str, *, allowed_roots: Sequence[Path]) -> bool:
    if not any(marker in candidate for marker in LEGACY_STAGING_MARKERS):
        return True
    if _is_allowed_toolchain_path(candidate):
        return True
    return _is_within_allowed_roots(candidate, allowed_roots)


def find_legacy_staging_paths(
    plist_bytes: bytes, *, allowed_roots: Sequence[Path] = ()
) -> list[str]:
    parsed = object_of(plistlib.loads, plist_bytes)
    hits: list[str] = []
    for text in _iter_plist_strings(parsed):
        if not any(marker in text for marker in LEGACY_STAGING_MARKERS):
            continue
        entries = text.split(os.pathsep) if os.pathsep in text else [text]
        if any(
            not _is_clean_staging_candidate(entry, allowed_roots=allowed_roots) for entry in entries
        ):
            hits.append(text)
    return hits


def validate_clean_plist(plist_bytes: bytes, *, allowed_roots: Sequence[Path] = ()) -> None:
    hits = find_legacy_staging_paths(plist_bytes, allowed_roots=allowed_roots)
    if hits:
        raise ValueError(
            "LaunchAgent plist contains legacy staging paths: " + ", ".join(sorted(set(hits)))
        )


def render_host_plist(
    *,
    host_home: Path,
    config_path: Path,
    user_home: Path,
    entry_script: Path,
    python_bin: Path,
    label: str,
    meiva_home: Path | None = None,
    extra_path: str = DEFAULT_EXTRA_PATH,
    extra_env: Mapping[str, str] | None = None,
    extra_args: Sequence[str] = (),
) -> bytes:
    resolved_home = host_home.resolve()
    logs_dir = resolved_home / "logs"
    env_vars: dict[str, str] = {
        "HOME": str(user_home.resolve()),
        "PATH": extra_path,
        "MEIVA_HOME": str((resolved_home if meiva_home is None else meiva_home).resolve()),
        "MEIVA_CONFIG_FETCH": "skip",
    }
    if extra_env:
        env_vars.update(extra_env)
    payload: dict[str, object] = {
        "Label": label,
        "ProgramArguments": [
            str(python_bin.resolve()),
            str(entry_script.resolve()),
            "--home",
            str(resolved_home),
            "--config",
            str(config_path.resolve()),
            *extra_args,
        ],
        "KeepAlive": True,
        "RunAtLoad": True,
        "ThrottleInterval": 5,
        "ExitTimeOut": 30,
        "WorkingDirectory": str(resolved_home),
        "StandardOutPath": str(logs_dir / "agent-host.out.log"),
        "StandardErrorPath": str(logs_dir / "agent-host.err.log"),
        "EnvironmentVariables": env_vars,
    }
    rendered = plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False)
    validate_clean_plist(rendered)
    return rendered


def render_web_plist(
    *,
    host_home: Path,
    user_home: Path,
    entry_script: Path,
    python_bin: Path,
    label: str,
    web_port: int = 8290,
    gateway_port: int = 8280,
    bind_host: str = "127.0.0.1",
    node_bin: Path | None = None,
    extra_path: str = DEFAULT_EXTRA_PATH,
    extra_env: Mapping[str, str] | None = None,
    extra_args: Sequence[str] = (),
) -> bytes:
    if not (1 <= web_port <= 65535):
        raise ValueError(f"Invalid web_port: {web_port}")
    if not (1 <= gateway_port <= 65535):
        raise ValueError(f"Invalid gateway_port: {gateway_port}")
    resolved_home = host_home.resolve()
    logs_dir = resolved_home / "logs"
    env_vars: dict[str, str] = {
        "HOME": str(user_home.resolve()),
        "PATH": extra_path,
        "NODE_ENV": "production",
        "NEXT_TELEMETRY_DISABLED": "1",
        "MEIVA_NODE_CHAT": "1",
        "MEIVA_NODE_GATEWAY_URL": f"http://127.0.0.1:{gateway_port}",
    }
    if extra_env:
        env_vars.update(extra_env)
    prog_args = [
        str(python_bin.resolve()),
        str(entry_script.resolve()),
        "--home",
        str(resolved_home),
        "--port",
        str(web_port),
        "--gateway-port",
        str(gateway_port),
        "--host",
        bind_host,
    ]
    if node_bin is not None:
        prog_args.extend(["--node-bin", str(node_bin.resolve())])
    prog_args.extend(extra_args)
    payload: dict[str, object] = {
        "Label": label,
        "ProgramArguments": prog_args,
        "KeepAlive": True,
        "RunAtLoad": True,
        "ThrottleInterval": 5,
        "ExitTimeOut": 30,
        "WorkingDirectory": str(resolved_home / "web"),
        "StandardOutPath": str(logs_dir / "web.out.log"),
        "StandardErrorPath": str(logs_dir / "web.err.log"),
        "EnvironmentVariables": env_vars,
    }
    rendered = plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False)
    validate_clean_plist(rendered)
    return rendered


def render_deploy_plist(
    *,
    host_home: Path,
    user_home: Path,
    python_bin: Path,
    source_root: Path,
    spec_path: Path,
    release_id: str,
    label: str,
    extra_path: str = DEFAULT_EXTRA_PATH,
) -> bytes:
    resolved_home = host_home.resolve()
    logs_dir = resolved_home / "logs"
    env_vars: dict[str, str] = {
        "HOME": str(user_home.resolve()),
        "PATH": extra_path,
        "MEIVA_HOME": str(resolved_home),
        "MEIVA_CONFIG_FETCH": "skip",
        "PYTHONPATH": str(source_root.resolve()),
    }
    payload: dict[str, object] = {
        "Label": label,
        "ProgramArguments": [
            str(_normalize_executable_path(python_bin)),
            "-m",
            "services.agent_runner.host_deploy.updater",
            "--spec",
            str(spec_path.resolve()),
        ],
        "KeepAlive": False,
        "RunAtLoad": True,
        "WorkingDirectory": str(resolved_home),
        "StandardOutPath": str(logs_dir / f"deploy-{validate_release_id(release_id)}.out.log"),
        "StandardErrorPath": str(logs_dir / f"deploy-{validate_release_id(release_id)}.err.log"),
        "EnvironmentVariables": env_vars,
    }
    rendered = plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False)
    validate_clean_plist(rendered, allowed_roots=(resolved_home,))
    return rendered
