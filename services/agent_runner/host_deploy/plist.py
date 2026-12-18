from __future__ import annotations

import argparse
import os
import plistlib
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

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


SIDECAR_MODULES: Final[dict[str, str]] = {
    "browser": "services.desktop.browser.daemon",
    "browser-mcp": "services.desktop.browser.mcp_daemon",
    "computer-mcp": "services.desktop.computer.mcp_daemon",
    "embeddinggemma": "services.derived.embeddinggemma.daemon",
    "memory-indexer": "services.derived.memory_indexer.daemon",
    "memory-search": "services.derived.memory_search.daemon",
    "pty-sessions": "services.agent_runner.pty_sessions.daemon",
}


def cloudflared_plist_label(node_name: str) -> str:
    # A sidecar by name and lifecycle (opt-in per host, never restarted by a release diff), but not
    # a Python module, so it stays out of SIDECAR_MODULES and the release-driven restart set.
    return f"io.meiva.host.{validate_node_name(node_name)}.sidecar.cloudflared"


def sidecar_plist_label(node_name: str, kind: str) -> str:
    if kind not in SIDECAR_MODULES:
        raise ValueError(f"Unknown sidecar kind: {kind}")
    return f"io.meiva.host.{validate_node_name(node_name)}.sidecar.{kind}"


def discover_installed_services(
    agents_dir: Path, node_name: str, *, host_label: str, web_label: str | None
) -> dict[str, str]:
    """Installed managed service kinds mapped to their launchd labels."""
    found: dict[str, str] = {}
    if (agents_dir / f"{host_label}.plist").is_file():
        found["host"] = host_label
    if web_label is not None and (agents_dir / f"{web_label}.plist").is_file():
        found["web"] = web_label
    for kind in SIDECAR_MODULES:
        label = sidecar_plist_label(node_name, kind)
        if (agents_dir / f"{label}.plist").is_file():
            found[kind] = label
    return found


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


def render_sidecar_plist(
    *,
    host_home: Path,
    user_home: Path,
    entry_script: Path,
    python_bin: Path,
    node_name: str,
    kind: str,
    daemon_args: Sequence[str] = (),
    extra_path: str = DEFAULT_EXTRA_PATH,
    extra_env: Mapping[str, str] | None = None,
) -> bytes:
    label = sidecar_plist_label(node_name, kind)
    resolved_home = host_home.resolve()
    env_vars: dict[str, str] = {
        "HOME": str(user_home.resolve()),
        "PATH": extra_path,
        "MEIVA_HOME": str(resolved_home),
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
            "--module",
            SIDECAR_MODULES[kind],
            "--",
            *daemon_args,
        ],
        working_directory=resolved_home,
        stdout_path=resolved_home / "logs" / f"sidecar-{kind}.out.log",
        stderr_path=resolved_home / "logs" / f"sidecar-{kind}.err.log",
        environment=env_vars,
    )


@dataclass(frozen=True, slots=True)
class CloudflaredPathRule:
    """One ordered ingress rule of a hostname: a path that matches `path` goes to local `port`."""

    path: str
    port: int


# meiva:note
# A path rule is a regular expression cloudflared matches against the request path. It must be
# anchored (`^`), so a rule never matches in the middle of a path by accident; it must compile; and
# it may not use the constructs Go's RE2 (cloudflared's engine) rejects: lookaround and
# backreferences. A quote or a control character would break the YAML scalar, so they fail too.
_RE2_UNSUPPORTED: Final[re.Pattern[str]] = re.compile(r"\(\?[=!]|\(\?<[=!]|\\[1-9]")
_UNSAFE_PATH_CHARS: Final[re.Pattern[str]] = re.compile(r"['\x00-\x1f\x7f]")


def validate_cloudflared_path_rule(hostname: str, rule: CloudflaredPathRule) -> None:
    if not rule.path.startswith("^"):
        raise ValueError(
            f"cloudflared path rule for {hostname} must be anchored with ^: {rule.path!r}"
        )
    if _UNSAFE_PATH_CHARS.search(rule.path) or _RE2_UNSUPPORTED.search(rule.path):
        raise ValueError(f"Unsafe cloudflared path rule for {hostname}: {rule.path!r}")
    try:
        _ = re.compile(rule.path)
    except re.error as error:
        raise ValueError(f"Invalid cloudflared path rule for {hostname}: {rule.path!r}") from error
    if not (1 <= rule.port <= 65535):
        raise ValueError(f"Invalid cloudflared path rule port for {hostname}: {rule.port}")


def render_cloudflared_config(
    *,
    tunnel: str,
    credentials_file: Path,
    hostnames: Sequence[str],
    origin_port: int,
    access_team: str | None = None,
    access_aud: Sequence[str] = (),
    access_hostnames: Sequence[str] | None = None,
    protocol: str | None = None,
    path_rules: Mapping[str, Sequence[CloudflaredPathRule]] | None = None,
) -> str:
    """cloudflared `config.yml`: each hostname goes to the single-origin front door.

    A hostname without path rules sends every path to `origin_port`. A hostname with path rules
    sends only the paths its ordered rules match, each to the rule's port, and answers 404 for the
    rest; an empty rule list makes the hostname answer 404 for everything. A final catch-all 404
    ends the ingress.

    With an Access team and audience tags, the connector validates Cloudflare Access JWTs on
    the ingress rules for the selected hostnames. Omit the selection to protect every hostname.
    """
    rules = dict(path_rules or {})
    _check_cloudflared(tunnel, hostnames, origin_port, protocol, rules)
    validate_cloudflared_access(hostnames, access_team, access_aud, access_hostnames)
    lines = [f"tunnel: {tunnel}", f"credentials-file: {credentials_file}"]
    if protocol is not None:
        lines.append(f"protocol: {protocol}")
    rule_access = (
        "    originRequest:",
        "      access:",
        "        required: true",
        f"        teamName: {access_team}",
        "        audTag:",
        *(f"          - {tag}" for tag in access_aud),
    )
    protected = hostnames if access_hostnames is None else access_hostnames
    access_by_host = dict.fromkeys(protected, rule_access) if access_team is not None else {}
    lines += _cloudflared_ingress(hostnames, origin_port, rules, access_by_host)
    return "\n".join(lines) + "\n"


def _check_cloudflared(
    tunnel: str,
    hostnames: Sequence[str],
    origin_port: int,
    protocol: str | None,
    rules: Mapping[str, Sequence[CloudflaredPathRule]],
) -> None:
    if not hostnames:
        raise ValueError("cloudflared needs at least one hostname")
    if not (1 <= origin_port <= 65535):
        raise ValueError(f"Invalid origin_port: {origin_port}")
    for value in (tunnel, *hostnames):
        if not re.fullmatch(r"[A-Za-z0-9._-]+", value):
            raise ValueError(f"Unsafe cloudflared value: {value!r}")
    if protocol is not None and protocol not in {"auto", "http2", "quic"}:
        raise ValueError(f"Invalid cloudflared protocol: {protocol!r}")
    if unknown := sorted(set(rules) - set(hostnames)):
        raise ValueError(f"cloudflared path rules name unknown hostnames: {', '.join(unknown)}")
    for hostname, host_rules in rules.items():
        for rule in host_rules:
            validate_cloudflared_path_rule(hostname, rule)


def validate_cloudflared_access(
    hostnames: Sequence[str],
    team: str | None,
    audience: Sequence[str],
    protected: Sequence[str] | None,
) -> None:
    """Reject incomplete Access settings or a selection outside the tunnel's hostnames."""
    if (team is None) != (not audience):
        raise ValueError("cloudflared access needs both a team name and audience tags")
    if team is not None and any(
        re.fullmatch(r"[A-Za-z0-9._-]+", value) is None for value in (team, *audience)
    ):
        raise ValueError("Unsafe cloudflared Access team or audience tag")
    if protected is not None and (team is None or not protected or set(protected) - set(hostnames)):
        raise ValueError("cloudflared access_hostnames needs Access settings and known hostnames")


def _cloudflared_ingress(
    hostnames: Sequence[str],
    origin_port: int,
    rules: Mapping[str, Sequence[CloudflaredPathRule]],
    access_by_host: Mapping[str, Sequence[str]],
) -> list[str]:
    lines = ["ingress:"]
    for hostname in hostnames:
        access = access_by_host.get(hostname, ())
        if hostname not in rules:
            lines += [
                f"  - hostname: {hostname}",
                f"    service: http://127.0.0.1:{origin_port}",
                *access,
            ]
            continue
        for rule in rules[hostname]:
            lines += [
                f"  - hostname: {hostname}",
                f"    path: '{rule.path}'",
                f"    service: http://127.0.0.1:{rule.port}",
                *access,
            ]
        lines += [f"  - hostname: {hostname}", "    service: http_status:404", *access]
    return [*lines, "  - service: http_status:404"]


def render_cloudflared_plist(
    *,
    host_home: Path,
    user_home: Path,
    cloudflared_bin: Path,
    config_path: Path,
    node_name: str,
    extra_path: str = DEFAULT_EXTRA_PATH,
) -> bytes:
    resolved_home = host_home.resolve()
    return render_unit_plist(
        label=cloudflared_plist_label(node_name),
        program_arguments=[
            str(cloudflared_bin),
            "tunnel",
            "--config",
            str(config_path),
            "--no-autoupdate",
            "run",
        ],
        working_directory=resolved_home,
        stdout_path=resolved_home / "logs" / "cloudflared.out.log",
        stderr_path=resolved_home / "logs" / "cloudflared.err.log",
        environment={"HOME": str(user_home.resolve()), "PATH": extra_path},
    )


# The release marker differs on every commit; counting it would restart everything each time.
RELEASE_MARKER: Final[str] = ".meiva-release.json"

_SHARED_BACKEND: Final[tuple[str, ...]] = (
    "base/",
    "pyproject.toml",
    "uv.lock",
    "scripts/host_ops/host_deploy/node_entry.py",
)


@dataclass(frozen=True)
class ManagedService:
    """One repo-backed LaunchAgent and the release paths whose change requires its restart."""

    kind: str
    watch: tuple[str, ...]
    excluded: tuple[str, ...] = ()

    def affected_by(self, path: str) -> bool:
        if any(path.startswith(prefix) for prefix in self.excluded):
            return False
        return any(
            path == rule or (rule.endswith("/") and path.startswith(rule)) for rule in self.watch
        )


MANAGED_SERVICES: Final[tuple[ManagedService, ...]] = (
    ManagedService(
        "host",
        (
            "services/agent_runner/",
            "meiva/",
            "meiva_builtins/",
            *_SHARED_BACKEND,
        ),
        excluded=("services/agent_runner/pty_sessions/",),
    ),
    ManagedService("web", ("ui/web/", "scripts/host_ops/host_deploy/web_entry.py")),
    ManagedService("browser", ("services/desktop/browser/", *_SHARED_BACKEND)),
    ManagedService("browser-mcp", ("services/desktop/browser/", *_SHARED_BACKEND)),
    ManagedService("computer-mcp", ("services/desktop/computer/", *_SHARED_BACKEND)),
    ManagedService("embeddinggemma", ("services/derived/embeddinggemma/", *_SHARED_BACKEND)),
    # meiva:note
    # The memory indexer and search service import the embedding provider modules, so a change
    # there restarts them too.
    ManagedService(
        "memory-indexer",
        ("services/derived/memory_indexer/", "services/derived/embeddinggemma/", *_SHARED_BACKEND),
    ),
    ManagedService(
        "memory-search",
        (
            "services/derived/memory_search/",
            "services/derived/memory_indexer/embeddings/",
            "services/derived/embeddinggemma/",
            *_SHARED_BACKEND,
        ),
    ),
    ManagedService("pty-sessions", ("services/agent_runner/pty_sessions/", *_SHARED_BACKEND)),
)


def affected_services(
    changed_paths: Iterable[str] | None,
    installed: Collection[str],
    *,
    force_restart_all: bool = False,
) -> tuple[str, ...]:
    """Installed service kinds to restart, in `MANAGED_SERVICES` order.

    `changed_paths=None` means there is no previous release to diff against.
    """
    candidates = [service for service in MANAGED_SERVICES if service.kind in installed]
    if force_restart_all or changed_paths is None:
        return tuple(service.kind for service in candidates)
    paths = [path for path in changed_paths if path != RELEASE_MARKER]
    return tuple(
        service.kind for service in candidates if any(service.affected_by(path) for path in paths)
    )
