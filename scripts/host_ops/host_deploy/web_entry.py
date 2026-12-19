# INVARIANT: launchd starts this file with the bare toolchain Python (no venv, no PYTHONPATH), so it
# must stay 100% stdlib: never import a third-party package or any module from this repository.
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import TypeGuard

_RELEASE_SCHEMA = "meiva-source-release/v1"
_RELEASE_FIELDS = frozenset({"schema", "commit", "code_version", "committed_at"})
_FULL_COMMIT = re.compile(r"[0-9a-f]{40}")


def resolve_web_target(
    home: Path,
    *,
    port: int = 8290,
    bind_host: str = "127.0.0.1",
    node_bin: Path | None = None,
    path_lookup: Callable[[str], str | None] = shutil.which,
    extra_args: Sequence[str] = (),
) -> tuple[Path, list[str], Path, str]:
    if not (1 <= port <= 65535):
        raise ValueError(f"Invalid web port: {port}")
    resolved_home = home.resolve()
    unified = resolved_home / "current" / "ui" / "web"
    current_dir = (
        unified if (unified / ".next" / "BUILD_ID").is_file() else resolved_home / "web" / "current"
    )
    if not current_dir.exists():
        raise FileNotFoundError(f"Current web release link does not exist: {current_dir}")
    web_root = current_dir.resolve()
    build_id_path = web_root / ".next" / "BUILD_ID"
    if not build_id_path.is_file():
        raise FileNotFoundError(f"Missing Next.js build manifest: {build_id_path}")
    build_id = build_id_path.read_text(encoding="utf-8").strip()
    if not build_id:
        raise ValueError(f"Empty Next.js BUILD_ID at {build_id_path}")
    next_cli = web_root / "node_modules" / "next" / "dist" / "bin" / "next"
    if not next_cli.is_file():
        raise FileNotFoundError(f"Missing Next.js binary entrypoint: {next_cli}")
    if node_bin is not None:
        resolved_node = node_bin.resolve()
        if not resolved_node.is_file():
            raise FileNotFoundError(f"Node executable not found: {resolved_node}")
    else:
        found = path_lookup("node")
        if found is None:
            raise FileNotFoundError("Node executable not found in PATH")
        resolved_node = Path(found).resolve()
    cmd = [
        str(resolved_node),
        "./node_modules/next/dist/bin/next",
        "start",
        "-H",
        bind_host,
        "-p",
        str(port),
        *extra_args,
    ]
    return resolved_node, cmd, web_root, build_id


def build_web_env(
    base_env: Mapping[str, str],
    *,
    gateway_port: int = 8280,
) -> dict[str, str]:
    if not (1 <= gateway_port <= 65535):
        raise ValueError(f"Invalid gateway port: {gateway_port}")
    env = dict(base_env)
    env["NODE_ENV"] = "production"
    env["NEXT_TELEMETRY_DISABLED"] = "1"
    env["MEIVA_NODE_GATEWAY_URL"] = f"http://127.0.0.1:{gateway_port}"
    return env


def _is_release_dict(value: object) -> TypeGuard[dict[str, object]]:
    # `json.loads` always keys JSON objects by strings; the TypeGuard narrows its decoded dict.
    return isinstance(value, dict)


def release_commit(marker: Path, parse: Callable[[str], object] = json.loads) -> str:
    # meiva:note
    # Parity with `base.native_process.loaded_commit.ReleaseRecord.parse`, kept local because
    # launchd runs this entrypoint with the bare toolchain Python (stdlib only). The shared
    # fixture `base/host/tests/fixtures/release_record_cases.json` pins both readers.
    record = parse(marker.read_text(encoding="utf-8"))
    if not _is_release_dict(record):
        raise ValueError(f"{marker}: a release record is a JSON object")
    if frozenset(record) != _RELEASE_FIELDS:
        raise ValueError(
            f"{marker}: fields must be exactly {sorted(_RELEASE_FIELDS)}, got {sorted(record)}"
        )
    if record["schema"] != _RELEASE_SCHEMA:
        raise ValueError(f"{marker}: schema {record['schema']!r} is not {_RELEASE_SCHEMA}")
    commit = record["commit"]
    version = record["code_version"]
    committed_at = record["committed_at"]
    if not isinstance(commit, str) or _FULL_COMMIT.fullmatch(commit) is None:
        raise ValueError(f"{marker}: commit must be 40 lowercase hex digits: {commit!r}")
    if type(version) is not int or version < 1:
        raise ValueError(f"{marker}: code_version must be a positive integer: {version!r}")
    if not isinstance(committed_at, str):
        raise TypeError(f"{marker}: committed_at must be an ISO-8601 string")
    try:
        moment = datetime.fromisoformat(committed_at)
    except ValueError as exc:
        raise ValueError(f"{marker}: committed_at is not ISO-8601: {committed_at!r}") from exc
    if moment.utcoffset() != timedelta(0):
        raise ValueError(f"{marker}: committed_at must be UTC: {committed_at!r}")
    return commit


class _WebEntryArgs(argparse.Namespace):
    home: Path
    port: int
    gateway_port: int
    host: str
    node_bin: Path | None


def main(argv: Sequence[str]) -> None:
    parser = argparse.ArgumentParser(
        description="Dynamic launchd entrypoint resolving <home>/web/current symlink."
    )
    _ = parser.add_argument("--home", type=Path, required=True)
    _ = parser.add_argument("--port", type=int, default=8290)
    _ = parser.add_argument("--gateway-port", type=int, default=8280)
    _ = parser.add_argument("--host", default="127.0.0.1")
    _ = parser.add_argument("--node-bin", type=Path, default=None)
    args = _WebEntryArgs()
    _namespace, remaining = parser.parse_known_args(list(argv), namespace=args)
    if remaining and remaining[0] == "--":
        remaining = remaining[1:]
    node_executable, cmd, web_root, _build_id = resolve_web_target(
        args.home,
        port=args.port,
        bind_host=args.host,
        node_bin=args.node_bin,
        extra_args=remaining,
    )
    env = build_web_env(os.environ, gateway_port=args.gateway_port)
    marker = web_root.parent.parent / ".meiva-release.json"
    if marker.is_file():
        env["MEIVA_WEB_RELEASE"] = f"rel-{release_commit(marker)}"
    os.chdir(web_root)
    os.execve(str(node_executable), cmd, env)  # noqa: S606 - explicit validated node runtime


if __name__ == "__main__":
    main(sys.argv[1:])
