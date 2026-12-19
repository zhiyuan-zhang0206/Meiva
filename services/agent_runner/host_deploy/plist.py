from __future__ import annotations

import argparse
import os
import plistlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

from .config import DEFAULT_EXTRA_PATH
from .contracts import validate_node_name, validate_release_id

LEGACY_STAGING_MARKERS: tuple[str, ...] = (".codex/staging", ".meiva-cutover-")
DEPLOY_PLIST_PREFIX: str = "io.meiva.deploy."
BRIDGE_PLIST_PREFIX: Final[str] = "io.meiva.bridge."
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


SIDECAR_MODULES: Final[dict[str, str]] = {
    "browser": "services.desktop.browser.daemon",
    "computer-mcp": "services.desktop.computer.mcp_daemon",
    "embeddinggemma": "services.derived.embeddinggemma.daemon",
    "memory-indexer": "services.derived.memory_indexer.daemon",
    "memory-search": "services.derived.memory_search.daemon",
    "pty-sessions": "services.agent_runner.pty_sessions.daemon",
}


def sidecar_plist_label(node_name: str, kind: str) -> str:
    if kind not in SIDECAR_MODULES:
        raise ValueError(f"Unknown sidecar kind: {kind}")
    return f"io.meiva.host.{validate_node_name(node_name)}.sidecar.{kind}"


def _browser_machine_name(argv: Sequence[str]) -> str | None:
    value: str | None = None
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--machine-name":
            if index + 1 >= len(argv):
                return None
            value = argv[index + 1]
            index += 2
            continue
        if arg.startswith("--machine-name="):
            value = arg.partition("=")[2]
        index += 1
    if value is None:
        return None
    name = value.strip()
    if not name or name.startswith("-"):
        return None
    return name


def validate_browser_sidecar_plist(plist: Path, raw: bytes, *, host_name: str) -> None:
    """Refuse an installed browser sidecar plist whose ProgramArguments lack the launch flag."""
    try:
        doc = object_of(plistlib.loads, raw)
    except (plistlib.InvalidFileException, ValueError) as exc:
        raise ValueError(
            f"Installed browser sidecar plist {plist} is unreadable; its ProgramArguments "
            f"must carry a non-blank `--machine-name <node>` (expected `--machine-name {host_name}`)"
        ) from exc
    args = doc.get("ProgramArguments") if is_object_dict(doc) else None
    argv = [arg for arg in args if isinstance(arg, str)] if is_object_list(args) else []
    if not is_object_list(args) or len(argv) != len(args) or _browser_machine_name(argv) is None:
        raise ValueError(
            f"Installed browser sidecar plist {plist} ProgramArguments are missing a non-blank "
            f"`--machine-name <node>`; add `--machine-name {host_name}` before restarting the "
            "browser unit"
        )


def discover_installed_services(
    agents_dir: Path, host_name: str, *, host_label: str, web_label: str | None
) -> dict[str, str]:
    """Installed managed service kinds mapped to their launchd labels."""
    found: dict[str, str] = {}
    if (agents_dir / f"{host_label}.plist").is_file():
        found["host"] = host_label
    web = web_label if web_label is not None else web_plist_label(host_name)
    if (agents_dir / f"{web}.plist").is_file():
        found["web"] = web
    for kind in SIDECAR_MODULES:
        label = sidecar_plist_label(host_name, kind)
        plist = agents_dir / f"{label}.plist"
        if plist.is_file():
            if kind == "browser":
                try:
                    raw = plist.read_bytes()
                except OSError as exc:
                    raise ValueError(
                        f"Cannot read installed browser sidecar plist {plist}: {exc}"
                    ) from exc
                validate_browser_sidecar_plist(plist, raw, host_name=host_name)
            found[kind] = label
    return found


class _BridgeEntryArgs(argparse.Namespace):
    home: Path


def _bridge_home(plist: Path, *, entry: Path, default_home: Path) -> Path | None:
    try:
        doc = object_of(plistlib.loads, plist.read_bytes())
    except (plistlib.InvalidFileException, ValueError) as exc:
        raise ValueError(f"Cannot read bridge LaunchAgent plist {plist}") from exc
    if not is_object_dict(doc) or doc.get("Label") != plist.stem:
        raise ValueError(f"Bridge LaunchAgent label does not match {plist}")
    args = doc.get("ProgramArguments")
    if not is_object_list(args):
        return None
    argv = [arg for arg in args if isinstance(arg, str)]
    if len(argv) != len(args):
        raise ValueError(f"Invalid bridge LaunchAgent ProgramArguments in {plist}")
    for index, arg in enumerate(argv[1:], start=1):
        if arg.startswith("-"):
            continue
        if not Path(arg).is_absolute() or Path(arg).resolve() != entry:
            return None
        parser = argparse.ArgumentParser(add_help=False, exit_on_error=False, allow_abbrev=False)
        _ = parser.add_argument("--home", type=Path, default=default_home)
        options = _BridgeEntryArgs()
        _ = parser.parse_known_args(argv[index + 1 :], namespace=options)
        return options.home
    return None


def discover_bridge_labels(
    agents_dir: Path, host_home: Path, *, default_home: Path
) -> tuple[str, ...]:
    """Find installed bridge jobs that launch through this home's release entrypoint."""
    entry = (host_home / "bin" / "node_entry.py").resolve()
    labels: list[str] = []
    for plist in sorted(agents_dir.glob(f"{BRIDGE_PLIST_PREFIX}*.plist")):
        home = _bridge_home(plist, entry=entry, default_home=default_home)
        if home is not None and home.is_absolute() and home.resolve() == host_home.resolve():
            labels.append(plist.stem)
    return tuple(labels)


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


# A long-running unit: launchd starts it at load, restarts it when it exits (no faster than every
# 5 seconds) and gives it 30 seconds to stop.
SERVICE_LIFECYCLE: Final[Mapping[str, object]] = {
    "KeepAlive": True,
    "RunAtLoad": True,
    "ThrottleInterval": 5,
    "ExitTimeOut": 30,
}


def dump_plist(
    payload: Mapping[str, object], *, allowed_roots: Sequence[Path] = (), sort_keys: bool = False
) -> bytes:
    """XML plist bytes of `payload`; raises ValueError when they name a legacy staging path."""
    rendered = plistlib.dumps(dict(payload), fmt=plistlib.FMT_XML, sort_keys=sort_keys)
    validate_clean_plist(rendered, allowed_roots=allowed_roots)
    return rendered


def render_unit_plist(
    *,
    label: str,
    program_arguments: Sequence[str],
    working_directory: Path,
    stdout_path: Path,
    stderr_path: Path,
    environment: Mapping[str, str],
    lifecycle: Mapping[str, object] = SERVICE_LIFECYCLE,
    allowed_roots: Sequence[Path] = (),
    sort_keys: bool = False,
) -> bytes:
    """The one LaunchAgent plist renderer: every Meiva unit is this shape.

    Keys come in the order `Label`, `ProgramArguments`, the `lifecycle` keys, `WorkingDirectory`,
    `StandardOutPath`, `StandardErrorPath`, `EnvironmentVariables`, unless `sort_keys` orders them.
    """
    return dump_plist(
        {
            "Label": label,
            "ProgramArguments": list(program_arguments),
            **lifecycle,
            "WorkingDirectory": str(working_directory),
            "StandardOutPath": str(stdout_path),
            "StandardErrorPath": str(stderr_path),
            "EnvironmentVariables": dict(environment),
        },
        allowed_roots=allowed_roots,
        sort_keys=sort_keys,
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
    }
    if extra_env:
        env_vars.update(extra_env)
    return render_unit_plist(
        label=label,
        program_arguments=[
            str(python_bin.resolve()),
            str(entry_script.resolve()),
            "--home",
            str(resolved_home),
            "--config",
            str(config_path.resolve()),
            *extra_args,
        ],
        working_directory=resolved_home,
        stdout_path=logs_dir / "agent-host.out.log",
        stderr_path=logs_dir / "agent-host.err.log",
        environment=env_vars,
    )


@dataclass(frozen=True, slots=True)
class DerivedHostPlist:
    """An installed host plist rendered again by this release; `dropped` are the carried
    arguments this release's host command line does not accept."""

    rendered: bytes
    dropped: tuple[str, ...]


def derive_host_plist(
    program_arguments: Sequence[str],
    *,
    parser: argparse.ArgumentParser,
    environment: Mapping[str, str],
    host_home: Path,
    user_home: Path,
    python_bin: Path,
    label: str,
    extra_path: str = DEFAULT_EXTRA_PATH,
) -> DerivedHostPlist:
    """Render an installed host plist again with this release's renderer and host `parser`.

    The installed arguments must have the `render_host_plist` form
    `<python> <dir>/node_entry.py --home <host_home> --config <config> <flag>...`. The config path,
    `environment` and the flags `parser` accepts are kept; the flags it does not know are dropped.
    `parser` must be built with `exit_on_error=False`. Raises ValueError for any other form or a
    value `parser` rejects.
    """
    args = list(program_arguments)
    entry = Path(args[1]).name if len(args) >= 6 else None
    if entry != "node_entry.py" or args[2:5:2] != ["--home", "--config"]:
        raise ValueError(f"host plist arguments are not a node_entry form: {args[:6]}")
    if Path(args[3]) != host_home:
        raise ValueError(f"host plist --home {args[3]} is not the host home {host_home}")
    prefix, carried = args[2:6], args[6:]
    try:
        known, unknown = parser.parse_known_args([*prefix, *carried])
        kept = _without(carried, unknown)
        again, rest = parser.parse_known_args([*prefix, *kept])
    except argparse.ArgumentError as error:
        raise ValueError(f"the host command line rejects an installed argument: {error}") from None
    if rest or again != known:
        raise ValueError(f"cannot separate the host arguments {unknown} from the accepted ones")
    rendered = render_host_plist(
        host_home=host_home,
        config_path=Path(args[5]),
        user_home=user_home,
        entry_script=host_home / "bin" / "node_entry.py",
        python_bin=python_bin,
        label=label,
        extra_path=extra_path,
        extra_env=environment,
        extra_args=kept,
    )
    return DerivedHostPlist(rendered, tuple(unknown))


def _without(tokens: Sequence[str], removed: Sequence[str]) -> list[str]:
    """`tokens` less `removed`, an in-order subsequence of them."""
    pending = list(removed)
    kept: list[str] = []
    for token in tokens:
        if pending and token == pending[0]:
            _ = pending.pop(0)
        else:
            kept.append(token)
    return kept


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
    return render_unit_plist(
        label=label,
        program_arguments=prog_args,
        working_directory=resolved_home,
        stdout_path=logs_dir / "web.out.log",
        stderr_path=logs_dir / "web.err.log",
        environment=env_vars,
    )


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
        "PYTHONPATH": str(source_root.resolve()),
    }
    return render_unit_plist(
        label=label,
        program_arguments=[
            str(_normalize_executable_path(python_bin)),
            "-m",
            "services.agent_runner.host_deploy.updater",
            "--spec",
            str(spec_path.resolve()),
        ],
        working_directory=resolved_home,
        stdout_path=logs_dir / f"deploy-{validate_release_id(release_id)}.out.log",
        stderr_path=logs_dir / f"deploy-{validate_release_id(release_id)}.err.log",
        environment=env_vars,
        lifecycle={"KeepAlive": False, "RunAtLoad": True},
        allowed_roots=(resolved_home,),
    )
