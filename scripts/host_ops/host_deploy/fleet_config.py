from __future__ import annotations

import json
import math
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Protocol

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    read_config,
    read_local_token,
)
from services.agent_runner.host_deploy import PeerControllerConfig
from services.agent_runner.host_deploy.contracts import resolve_host_config_path
from services.agent_runner.host_deploy.plist import (
    CloudflaredPathRule,
    validate_cloudflared_access,
    validate_cloudflared_path_rule,
)

from .fleet_services import FleetServices, parse_services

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
        "single_origin",
        "extra_path",
        *_REQUIRED_STR_KEYS,
    }
)


class Runner(Protocol):
    def __call__(
        self, argv: Sequence[str], stdin: bytes | None = None, /
    ) -> tuple[int, str, str]: ...


_LABEL_RE = re.compile(r"[A-Za-z0-9._-]+")


@dataclass(frozen=True, slots=True)
class CloudflaredTarget:
    """The public tunnel a host runs; each hostname routes to the single-origin port.

    `path_rules` restricts a hostname to an ordered allowlist of path rules (everything else on that
    hostname is a 404); a hostname without an entry sends every path to the single-origin port.
    """

    bin: str
    tunnel: str
    credentials_file: str
    hostnames: tuple[str, ...]
    # Cloudflare Access enforced by the connector itself; both or neither.
    access_team: str | None = None
    access_aud: tuple[str, ...] = ()
    protocol: str | None = None
    path_rules: tuple[tuple[str, tuple[CloudflaredPathRule, ...]], ...] = ()
    access_hostnames: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class SingleOriginTarget:
    """Opt-in single-origin front door: the Agent Host browser port serves web and API alike.

    The web server stays on loopback at `web_port`; `cloudflared` (when set) is the only public
    ingress and points at `browser_port`; `retire_labels` are launchd jobs of the old split
    routing that the `retire` phase removes once the new ingress is confirmed.
    """

    cloudflared: CloudflaredTarget | None = None
    retire_labels: tuple[str, ...] = ()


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
    single_origin: SingleOriginTarget | None = None


@dataclass(frozen=True, slots=True)
class FleetConfig:
    hosts: dict[str, FleetHostTarget]
    controller_home: str | None = None
    services: FleetServices = field(default_factory=FleetServices)


@dataclass(frozen=True, slots=True)
class HostRolloutResult:
    name: str
    ssh_target: str | None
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
    # "ok" (committed), "rolled back" or "failed"; and the controller-measured seconds of each
    # phase this host went through: prepare, activate, commit or rollback.
    outcome: str = ""
    phase_s: dict[str, float] = field(default_factory=dict)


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
    completed = subprocess.run(list(argv), input=stdin, capture_output=True, check=False)  # noqa: S603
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


def _str_tuple(value: object, *, field: str) -> tuple[str, ...]:
    if not is_object_list(value):
        raise TypeError(f"{field} must be a list")
    return tuple(_require_non_empty_str(v, field=field) for v in value)


def _parse_path_rules(
    raw: object, *, prefix: str
) -> tuple[tuple[str, tuple[CloudflaredPathRule, ...]], ...]:
    """`{hostname: [{"path": "^...", "port": 8280}, ...]}`, order kept, each rule validated."""
    if not is_object_dict(raw):
        raise ValueError(f"{prefix} must be a JSON object")
    parsed: list[tuple[str, tuple[CloudflaredPathRule, ...]]] = []
    for hostname, rules in raw.items():
        if not is_object_list(rules):
            raise ValueError(f"{prefix}[{hostname!r}] must be a list")
        host_rules: list[CloudflaredPathRule] = []
        for index, rule in enumerate(rules):
            where = f"{prefix}[{hostname!r}][{index}]"
            if not is_object_dict(rule):
                raise ValueError(f"{where} must be a JSON object")
            if unknown := sorted(set(rule) - {"path", "port"}):
                raise ValueError(f"Unknown keys in {where}: {', '.join(unknown)}")
            parsed_rule = CloudflaredPathRule(
                path=_require_non_empty_str(rule.get("path"), field=f"{where}.path"),
                port=_require_port(rule.get("port"), field=f"{where}.port"),
            )
            validate_cloudflared_path_rule(hostname, parsed_rule)
            host_rules.append(parsed_rule)
        parsed.append((hostname, tuple(host_rules)))
    return tuple(parsed)


def _parse_cloudflared(cf: object, *, prefix: str) -> CloudflaredTarget:
    if not is_object_dict(cf):
        raise ValueError(f"{prefix} must be a JSON object")
    if unknown := sorted(
        set(cf)
        - {
            "bin",
            "tunnel",
            "credentials_file",
            "hostnames",
            "access_team",
            "access_aud",
            "access_hostnames",
            "protocol",
            "path_rules",
        }
    ):
        raise ValueError(f"Unknown keys in {prefix}: {', '.join(unknown)}")
    names = cf.get("hostnames")
    if not is_object_list(names) or not names:
        raise ValueError(f"{prefix}.hostnames must be a non-empty list")
    parsed = CloudflaredTarget(
        bin=_require_non_empty_str(cf.get("bin"), field=f"{prefix}.bin"),
        tunnel=_require_non_empty_str(cf.get("tunnel"), field=f"{prefix}.tunnel"),
        credentials_file=_require_non_empty_str(
            cf.get("credentials_file"), field=f"{prefix}.credentials_file"
        ),
        hostnames=tuple(_require_non_empty_str(n, field=f"{prefix}.hostnames") for n in names),
        access_team=_opt_str(cf.get("access_team"), field=f"{prefix}.access_team"),
        access_aud=_str_tuple(cf.get("access_aud", []), field=f"{prefix}.access_aud"),
        access_hostnames=_str_tuple(cf["access_hostnames"], field=f"{prefix}.access_hostnames")
        if "access_hostnames" in cf
        else None,
        protocol=_opt_str(cf.get("protocol"), field=f"{prefix}.protocol"),
        path_rules=_parse_path_rules(cf.get("path_rules", {}), prefix=f"{prefix}.path_rules"),
    )
    if unknown_hosts := sorted({name for name, _ in parsed.path_rules} - set(parsed.hostnames)):
        raise ValueError(f"{prefix}.path_rules names unknown hostnames: {', '.join(unknown_hosts)}")
    validate_cloudflared_access(
        parsed.hostnames, parsed.access_team, parsed.access_aud, parsed.access_hostnames
    )
    if bad := [v for v in (parsed.tunnel, *parsed.hostnames) if not _LABEL_RE.fullmatch(v)]:
        raise ValueError(f"{prefix} has unsafe values: {', '.join(bad)}")
    return parsed


def _parse_retire_labels(labels: object, *, prefix: str) -> tuple[str, ...]:
    if not is_object_list(labels):
        raise TypeError(f"{prefix} must be a list")
    retire = tuple(_require_non_empty_str(v, field=prefix) for v in labels)
    if bad := [v for v in retire if not _LABEL_RE.fullmatch(v)]:
        raise ValueError(f"{prefix} has unsafe labels: {', '.join(bad)}")
    return retire


def _parse_single_origin(raw: object, *, prefix: str) -> SingleOriginTarget:
    if not is_object_dict(raw):
        raise ValueError(f"{prefix} must be a JSON object")
    if unknown := sorted(set(raw) - {"cloudflared", "retire_labels"}):
        raise ValueError(f"Unknown keys in {prefix}: {', '.join(unknown)}")
    cf = raw.get("cloudflared")
    return SingleOriginTarget(
        cloudflared=None if cf is None else _parse_cloudflared(cf, prefix=f"{prefix}.cloudflared"),
        retire_labels=_parse_retire_labels(
            raw.get("retire_labels", []), prefix=f"{prefix}.retire_labels"
        ),
    )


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
        single_origin=(
            None
            if raw.get("single_origin") is None
            else _parse_single_origin(raw["single_origin"], prefix=f"{prefix}.single_origin")
        ),
    )


def load_fleet_config(path: Path) -> FleetConfig:
    doc = object_of(json.loads, path.read_text(encoding="utf-8"))
    if not is_object_dict(doc):
        raise ValueError("Fleet config must be a JSON object")
    if unknown_top := sorted(set(doc) - {"hosts", "controller_home", "services"}):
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
    return FleetConfig(
        hosts=hosts,
        controller_home=controller_home,
        services=parse_services(doc.get("services"), set(hosts)),
    )


def load_peer_controller(controller_home: Path, *, owner_uid: int) -> PeerControllerConfig:
    resolved_home = controller_home.resolve()
    cfg = read_config(resolve_host_config_path(resolved_home), home=resolved_home)
    if cfg.peer is None:
        raise ValueError(f"Controller node config at {resolved_home} has no 'peer' section")
    key_bytes = cfg.peer.read_enrolled_key(home=resolved_home, owner_uid=owner_uid)
    signer = Ed25519PrivateKey.from_private_bytes(key_bytes)
    bearer_token = read_local_token(cfg.peer.cluster_token_file, home=resolved_home)
    # A host's own peer endpoints never list itself; the controller reaches its own host through
    # the peer listener it serves, like every other host.
    own_endpoint = str(httpx.URL(scheme="http", host=cfg.peer.host, port=cfg.peer.port))
    return PeerControllerConfig(
        node=cfg.node,
        cluster=cfg.cluster,
        host_home=resolved_home,
        sign=signer.sign,
        signer_kind="node",
        bearer_token=bearer_token,
        endpoints={**cfg.peer.endpoints, cfg.node: own_endpoint},
    )
