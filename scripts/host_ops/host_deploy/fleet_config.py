from __future__ import annotations

import json
import math
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal, Protocol

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    read_config,
    read_local_token,
)
from services.agent_runner.host_deploy import PeerControllerConfig
from services.agent_runner.host_deploy.contracts import resolve_host_config_path

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:/@-]+$")
_DEFAULT_EXTRA_PATH: Final[str] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
_REQUIRED_STR_KEYS: Final[tuple[str, ...]] = (
    "host_home",
    "python_bin",
    "uv_bin",
    "node_bin",
    "pnpm_bin",
    "host_label",
)
_ALLOWED_HOST_KEYS: Final[frozenset[str]] = frozenset(
    {
        "name",
        "ssh_target",
        "peer_url",
        "node_name",
        "web_label",
        "browser_port",
        "web_port",
        "health_timeout_s",
        "web_health_timeout_s",
        "drain_timeout_s",
        "force",
        "backup_host_db",
        "extra_path",
        *_REQUIRED_STR_KEYS,
    }
)


class Runner(Protocol):
    def __call__(
        self, argv: Sequence[str], stdin: bytes | None = None, /
    ) -> tuple[int, str, str]: ...


ArchiveBuilder = Callable[[Path, str, str | None], bytes]
TransportMode = Literal["peer", "ssh", "auto"]


@dataclass(frozen=True, slots=True)
class FleetHostTarget:
    name: str
    ssh_target: str | None
    host_home: str
    python_bin: str
    uv_bin: str
    node_bin: str
    pnpm_bin: str
    host_label: str
    web_label: str | None
    browser_port: int = 8280
    web_port: int = 8290
    health_timeout_s: float = 30.0
    web_health_timeout_s: float = 30.0
    backup_host_db: bool = True
    extra_path: str = _DEFAULT_EXTRA_PATH
    peer_url: str | None = None
    node_name: str | None = None
    drain_timeout_s: float = 120.0
    force: bool = False


@dataclass(frozen=True, slots=True)
class FleetConfig:
    hosts: dict[str, FleetHostTarget]
    controller_home: str | None = None


@dataclass(frozen=True, slots=True)
class ComponentRolloutResult:
    component: str
    status: str
    ok: bool
    release_id: str | None = None
    previous_target: str | None = None
    rolled_back: bool = False
    message: str = ""


@dataclass(frozen=True, slots=True)
class HostRolloutResult:
    name: str
    ssh_target: str | None
    ok: bool
    backend: ComponentRolloutResult | None = None
    web: ComponentRolloutResult | None = None
    message: str = ""
    # Controller-side and target-side stage records for this host, plus flat ``<stage>_s`` totals.
    stages: tuple[dict[str, object], ...] = ()
    timings: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class FleetRolloutResult:
    ref: str
    sha: str
    release_id: str
    dry_run: bool
    ok: bool
    hosts: tuple[HostRolloutResult, ...]
    message: str = ""
    # Fleet-wide controller timings: git_sha_s, archive_stage_s, backend_bytes, web_bytes.
    controller_timings: dict[str, float] = field(default_factory=dict)


def default_runner(argv: Sequence[str], stdin: bytes | None = None) -> tuple[int, str, str]:
    completed = subprocess.run(list(argv), input=stdin, capture_output=True, check=False)  # noqa: S603
    stdout = completed.stdout.decode("utf-8", errors="replace") if completed.stdout else ""
    stderr = completed.stderr.decode("utf-8", errors="replace") if completed.stderr else ""
    return completed.returncode, stdout, stderr


def default_archive_builder(repo_path: Path, sha: str, subpath: str | None = None) -> bytes:
    cmd = ["git", "-C", str(repo_path), "archive", sha]
    if subpath is not None:
        cmd.extend(["--", subpath])
    completed = subprocess.run(cmd, capture_output=True, check=False)  # noqa: S603
    if completed.returncode != 0:
        err = completed.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git archive failed for {sha}: {err}")
    return completed.stdout


def _require_non_empty_str(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    stripped = value.strip()
    if not stripped or "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError(f"{field} must be a non-empty single-line string")
    return stripped


def _opt_str(value: object, *, field: str) -> str | None:
    return None if value is None else _require_non_empty_str(value, field=field)


def _require_port(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field} must be an integer port")
    if not (1 <= value <= 65535):
        raise ValueError(f"{field} must be in 1..65535, got {value}")
    return value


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
    for req_key in _REQUIRED_STR_KEYS:
        if req_key not in raw:
            raise ValueError(f"hosts[{host_key!r}] missing required key {req_key!r}")

    prefix = f"hosts[{host_key!r}]"
    if (declared_name := raw.get("name")) is not None and (
        parsed := _require_non_empty_str(declared_name, field=f"{prefix}.name")
    ) != host_key:
        raise ValueError(f"{prefix}.name ({parsed!r}) must match host key {host_key!r}")

    ssh_target = _opt_str(raw.get("ssh_target"), field=f"{prefix}.ssh_target")
    if ssh_target is not None and not _SAFE_TOKEN_RE.fullmatch(ssh_target):
        raise ValueError(f"{prefix}.ssh_target contains unsafe characters")

    peer_url = _opt_str(raw.get("peer_url"), field=f"{prefix}.peer_url")
    if peer_url is not None:
        parsed_url = httpx.URL(peer_url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.host:
            raise ValueError(f"{prefix}.peer_url must be a valid http(s) URL")

    def req(key: str) -> str:
        return _require_non_empty_str(raw[key], field=f"{prefix}.{key}")

    def _opt(key: str) -> str | None:
        return _opt_str(raw.get(key), field=f"{prefix}.{key}")

    def _port(key: str, default: int) -> int:
        return _require_port(raw.get(key, default), field=f"{prefix}.{key}")

    def _timeout(key: str, default: float = 30.0) -> float:
        return _require_positive_timeout(raw.get(key, default), field=f"{prefix}.{key}")

    return FleetHostTarget(
        name=host_key,
        ssh_target=ssh_target,
        host_home=req("host_home"),
        python_bin=req("python_bin"),
        uv_bin=req("uv_bin"),
        node_bin=req("node_bin"),
        pnpm_bin=req("pnpm_bin"),
        host_label=req("host_label"),
        web_label=_opt("web_label"),
        browser_port=_port("browser_port", 8280),
        web_port=_port("web_port", 8290),
        health_timeout_s=_timeout("health_timeout_s"),
        web_health_timeout_s=_timeout("web_health_timeout_s"),
        backup_host_db=_require_bool(
            raw.get("backup_host_db", True), field=f"{prefix}.backup_host_db"
        ),
        extra_path=_require_non_empty_str(
            raw.get("extra_path", _DEFAULT_EXTRA_PATH), field=f"{prefix}.extra_path"
        ),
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


def load_peer_controller(controller_home: Path, *, owner_uid: int) -> PeerControllerConfig:
    resolved_home = controller_home.resolve()
    cfg = read_config(resolve_host_config_path(resolved_home), home=resolved_home)
    if cfg.peer is None:
        raise ValueError(f"Controller node config at {resolved_home} has no 'peer' section")
    key_bytes = cfg.peer.read_enrolled_key(home=resolved_home, owner_uid=owner_uid)
    signer = Ed25519PrivateKey.from_private_bytes(key_bytes)
    bearer_token = (
        None
        if cfg.peer.cluster_token_file is None
        else read_local_token(cfg.peer.cluster_token_file, home=resolved_home)
    )
    return PeerControllerConfig(
        node=cfg.node,
        cluster=cfg.cluster,
        host_home=resolved_home,
        sign=signer.sign,
        signer_kind="node",
        bearer_token=bearer_token,
        endpoints=dict(cfg.peer.endpoints),
    )


def skipped_web(message: str) -> ComponentRolloutResult:
    return ComponentRolloutResult(component="web", status="skipped", ok=True, message=message)
