from __future__ import annotations

import json
import math
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Protocol

import httpx

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.lifecycle import child_environment, run_bounded
from base.host.env.process_lifecycle import DeployOperation, ProcessKind, deploy_timeout_s
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    read_bootstrap_config,
    read_local_token,
)
from meiva_meta_harness.host.git.gitenv import git_env
from meiva_meta_harness.host_deploy import PeerControllerConfig
from meiva_meta_harness.host_deploy.contracts import resolve_host_config_path

_ALLOWED_HOST_KEYS: Final[frozenset[str]] = frozenset(
    {
        "name",
        "peer_url",
        "node_name",
        "health_timeout_s",
        "web_health_timeout_s",
        "drain_timeout_s",
        "force",
    }
)


class Runner(Protocol):
    def __call__(
        self, argv: Sequence[str], stdin: bytes | None = None, /
    ) -> tuple[int, str, str]: ...


@dataclass(frozen=True, slots=True)
class FleetHostTarget:
    name: str
    health_timeout_s: float = 30.0
    web_health_timeout_s: float = 30.0
    peer_url: str | None = None
    node_name: str | None = None
    drain_timeout_s: float = 120.0
    force: bool = False


@dataclass(frozen=True, slots=True)
class FleetConfig:
    hosts: dict[str, FleetHostTarget]
    controller_home: str | None = None


@dataclass(frozen=True, slots=True)
class HostRolloutResult:
    name: str
    ok: bool
    message: str = ""
    # Which managed services the activation restarted or left running, and how the release arrived.
    restarted_services: tuple[str, ...] = ()
    skipped_services: tuple[str, ...] = ()
    bundle_kind: str | None = None
    cache_hits: tuple[str, ...] = ()
    host_downtime_external_s: float | None = None
    host_downtime_internal_s: float | None = None
    # Controller-side and target-side stage records for this host, plus flat ``<stage>_s`` totals.
    stages: tuple[dict[str, object], ...] = ()
    timings: dict[str, float] = field(default_factory=dict)
    # "ok" (active on the target), "failed" or "unconfirmed"; and the controller-measured seconds of
    # each phase this host went through: prepare, activate.
    outcome: str = ""
    phase_s: dict[str, float] = field(default_factory=dict)
    # Where the host's release pointers stand after the update, and the service that failed.
    current_target: str | None = None
    previous_target: str | None = None
    failed_service: str | None = None
    # Whether a failed activation left the host quiesced without reloading it.
    quiesced: bool = False


@dataclass(frozen=True, slots=True)
class FleetRolloutResult:
    ref: str
    sha: str
    release_id: str
    dry_run: bool
    ok: bool
    hosts: tuple[HostRolloutResult, ...]
    message: str = ""
    # Fleet-wide controller timings: git_sha_s, bundle_stage_s, prepare_wall_s, activate_wall_s,
    # fleet_wall_s (true elapsed wall clock, never a sum of concurrent host durations), full_bytes,
    # delta_bytes.
    controller_timings: dict[str, float] = field(default_factory=dict)


def default_runner(argv: Sequence[str], stdin: bytes | None = None) -> tuple[int, str, str]:
    kind = ProcessKind.DEPLOY_CHILD
    timeout = deploy_timeout_s(DeployOperation.GIT)
    try:
        completed = run_bounded(
            kind,
            argv,
            timeout,
            input=stdin,
            capture_output=True,
            env=git_env(child_environment(kind)),
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]} timed out after {timeout:g}s"
    stdout = completed.stdout.decode("utf-8", errors="replace") if completed.stdout else ""
    stderr = completed.stderr.decode("utf-8", errors="replace") if completed.stderr else ""
    return completed.returncode, stdout, stderr


def _require_non_empty_str(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    stripped = value.strip()
    if not stripped or "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError(f"{field} must be a non-empty single-line string")
    return stripped


def _opt_str(value: object, *, field: str) -> str | None:
    return None if value is None else _require_non_empty_str(value, field=field)


def _require_positive_timeout(value: object, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field} must be a positive number")
    number = float(value)
    if not math.isfinite(number) or number <= 0.0:
        raise ValueError(f"{field} must be finite and > 0, got {value}")
    return number


def _require_bool(value: object, *, field: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{field} must be a boolean")
    return value


def _parse_host_target(host_key: str, raw: object) -> FleetHostTarget:
    if not is_object_dict(raw):
        raise ValueError(f"hosts[{host_key!r}] must be a JSON object")
    if unknown := sorted(set(raw) - _ALLOWED_HOST_KEYS):
        raise ValueError(f"Unknown keys in hosts[{host_key!r}]: {', '.join(unknown)}")
    prefix = f"hosts[{host_key!r}]"
    if (declared_name := raw.get("name")) is not None and (
        parsed := _require_non_empty_str(declared_name, field=f"{prefix}.name")
    ) != host_key:
        raise ValueError(f"{prefix}.name ({parsed!r}) must match host key {host_key!r}")

    peer_url = _opt_str(raw.get("peer_url"), field=f"{prefix}.peer_url")
    if peer_url is not None:
        parsed_url = httpx.URL(peer_url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.host:
            raise ValueError(f"{prefix}.peer_url must be a valid http(s) URL")

    def _opt(key: str) -> str | None:
        return _opt_str(raw.get(key), field=f"{prefix}.{key}")

    def _timeout(key: str, default: float = 30.0) -> float:
        return _require_positive_timeout(raw.get(key, default), field=f"{prefix}.{key}")

    return FleetHostTarget(
        name=host_key,
        health_timeout_s=_timeout("health_timeout_s"),
        web_health_timeout_s=_timeout("web_health_timeout_s"),
        peer_url=peer_url,
        node_name=_opt("node_name"),
        drain_timeout_s=_timeout("drain_timeout_s", 120.0),
        force=_require_bool(raw.get("force", False), field=f"{prefix}.force"),
    )


def load_fleet_config(path: Path) -> FleetConfig:
    doc = object_of(json.loads, path.read_text(encoding="utf-8"))
    if not is_object_dict(doc):
        raise ValueError("Fleet config must be a JSON object")
    if unknown_top := sorted(set(doc) - {"hosts", "controller_home"}):
        raise ValueError(f"Unknown top-level fleet config keys: {', '.join(unknown_top)}")
    raw_hosts = doc.get("hosts")
    if not is_object_dict(raw_hosts) or not raw_hosts:
        raise ValueError("Fleet config 'hosts' must be a non-empty JSON object")

    hosts: dict[str, FleetHostTarget] = {}
    for raw_key, raw_entry in raw_hosts.items():
        host_key = _require_non_empty_str(raw_key, field="host key")
        if any(ch.isspace() for ch in host_key):
            raise ValueError(f"Host key must not contain whitespace: {host_key!r}")
        hosts[host_key] = _parse_host_target(host_key, raw_entry)
    controller_home = _opt_str(doc.get("controller_home"), field="controller_home")
    return FleetConfig(hosts=hosts, controller_home=controller_home)


def load_peer_controller(controller_home: Path) -> PeerControllerConfig:
    resolved_home = controller_home.resolve()
    cfg = read_bootstrap_config(resolve_host_config_path(resolved_home), home=resolved_home)
    if cfg.peer is None:
        raise ValueError(f"Controller node config at {resolved_home} has no 'peer' section")
    bearer_token = read_local_token(cfg.peer.cluster_token_file, home=resolved_home)
    # A host's own peer endpoints never list itself; the controller reaches its own host through
    # the peer listener it serves, like every other host.
    own_endpoint = str(httpx.URL(scheme="http", host=cfg.peer.host, port=cfg.peer.port))
    return PeerControllerConfig(
        node=cfg.node,
        host_home=resolved_home,
        bearer_token=bearer_token,
        endpoints={**cfg.peer.endpoints, cfg.node: own_endpoint},
    )
