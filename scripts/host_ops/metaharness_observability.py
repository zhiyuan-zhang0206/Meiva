from __future__ import annotations

import argparse
import json
import os
import plistlib
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from base.cluster.machine import MachineRoles
from base.deploy.release.collector import plan as collector_plan
from base.host.atomic_io import write_bytes_atomic
from base.host.db_authority.unit import telemetry_bearer
from base.paths import otel_collector_active_config, otel_collector_config, otel_collector_dir
from base.telemetry.lgtm_local import (
    BACKENDS,
    LgtmSettings,
    service_argv,
    service_environment,
)
from cli.commands.observability.inputs import CollectorSettings
from cli.commands.observability.otel_collector import generate_config
from cli.commands.observability.plans.observability_config import (
    DataPlaneInputs,
    ObservabilityConfig,
)
from services.supervision.healthchecks.otel_collector import probe_collector_at, queue_pressure

NodeRole = Literal["station", "peer"]
Runner = Callable[[Sequence[str]], int]

DEFAULT_OTLP_PORT = 4318
DEFAULT_STATION_OTLP_PORT = 4319
DEFAULT_HARNESS_PORT = 20702
DEFAULT_METRICS_PORT = 8888
DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class _StaticMachine:
    machine_name: str
    machine_host: str
    machine_roles: MachineRoles

    def name(self) -> str:
        return self.machine_name

    def host(self) -> str:
        return self.machine_host

    def role(self) -> MachineRoles:
        return self.machine_roles

    def description(self) -> str | None:
        return None


@dataclass(frozen=True)
class RenderSpec:
    repo: Path
    node_home: Path
    node_name: str
    node_host: str
    role: NodeRole
    legacy_home: Path
    station_url: str = ""
    station_otlp_port: int = DEFAULT_STATION_OTLP_PORT
    otlp_port: int = DEFAULT_OTLP_PORT
    harness_port: int = DEFAULT_HARNESS_PORT
    metrics_port: int = DEFAULT_METRICS_PORT
    token: str | None = None


@dataclass(frozen=True)
class LaunchdSpec:
    label: str
    program_arguments: tuple[str, ...]
    stdout_path: Path
    stderr_path: Path
    environment: dict[str, str]
    working_directory: Path | None = None


def _parse_dotenv_values(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        cleaned = value.strip()
        if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
            cleaned = cleaned[1:-1]
        values[key.strip()] = cleaned
    return values


def resolve_cluster_token(
    node_home: Path, legacy_home: Path, explicit: str | None = None
) -> str | None:
    if explicit is not None and explicit.strip():
        return explicit.strip()
    for home in (node_home, legacy_home):
        token = telemetry_bearer(home.resolve())
        if token:
            return token
        env_values = _parse_dotenv_values(home / ".env")
        secret = env_values.get("MEIVA_CLUSTER_SECRET", "").strip()
        if secret:
            return secret
    return None


def resolve_station_url(legacy_home: Path, explicit: str = "") -> str:
    if explicit.strip():
        return explicit.strip().rstrip("/")
    env_values = _parse_dotenv_values(legacy_home / ".env")
    return env_values.get("MEIVA_OBSERVABILITY_URL", "").strip().rstrip("/")


def _default_collector_settings(spec: RenderSpec, *, station_url: str) -> CollectorSettings:
    obs = ObservabilityConfig(
        observability_url=station_url if spec.role == "peer" else "",
        observability_otlp_port=spec.station_otlp_port,
        telemetry_otlp_enabled=True,
        telemetry_otlp_port=spec.otlp_port,
        harness_otlp_port=spec.harness_port,
        gateway_otlp_endpoint="",
        telemetry_tempo_endpoint="http://127.0.0.1:14318",
        telemetry_tempo_query_url="http://127.0.0.1:3200",
        telemetry_loki_url="http://127.0.0.1:3100",
        telemetry_prometheus_url="http://127.0.0.1:9090",
        telemetry_grafana_url="http://127.0.0.1:3000",
        lgtm_listen_host="127.0.0.1",
        lgtm_grafana_listen_host="127.0.0.1",
        lgtm_loki_port=3100,
        lgtm_loki_grpc_port=9096,
        lgtm_grafana_port=3000,
        otel_collector_metrics_port=spec.metrics_port,
        lgtm_tempo_grpc_port=9095,
        lgtm_tempo_retention_hours=168,
        lgtm_storage_dir="",
    )
    plane = DataPlaneInputs(db_url="", redis_url="", redis_admin_password="", is_remote=False)
    download = collector_plan.DownloadLimits(
        total_budget_s=60.0,
        socket_timeout_s=15.0,
        attempts=1,
        retry_backoff_s=1.0,
        progress_interval_s=5.0,
    )
    return CollectorSettings(observability=obs, data_plane=plane, download=download)


def _roles_for(role: NodeRole) -> MachineRoles:
    if role == "station":
        return frozenset({"observability-station"})
    return frozenset({"gateway"})


def render_pg_free_config(spec: RenderSpec) -> tuple[Path, str]:
    station_url = resolve_station_url(spec.legacy_home, spec.station_url)
    token = resolve_cluster_token(spec.node_home, spec.legacy_home, spec.token)
    roles = _roles_for(spec.role)
    settings = _default_collector_settings(spec, station_url=station_url)
    machine = _StaticMachine(
        machine_name=spec.node_name,
        machine_host=spec.node_host,
        machine_roles=roles,
    )
    rendered = generate_config(
        spec.repo,
        spec.node_home,
        roles,
        settings=settings,
        database_factory=None,
        machine=machine,
        pg_enabled=False,
        bearer_override=token,
    )
    dest_dir = otel_collector_dir(spec.node_home)
    dest_dir.mkdir(parents=True, exist_ok=True)
    (spec.node_home / "logs").mkdir(parents=True, exist_ok=True)
    encoded = rendered.encode("utf-8")
    write_bytes_atomic(otel_collector_config(spec.node_home), encoded, mode=0o600, suffix="")
    active_path = otel_collector_active_config(spec.node_home)
    write_bytes_atomic(active_path, encoded, mode=0o600, suffix="")
    return active_path, rendered


def otel_collector_binary(node_home: Path, legacy_home: Path) -> Path:
    local_bin = otel_collector_dir(node_home) / collector_plan.BINARY_NAME
    if local_bin.is_file():
        return local_bin
    return otel_collector_dir(legacy_home) / collector_plan.BINARY_NAME


def _default_lgtm_settings() -> LgtmSettings:
    return LgtmSettings(
        loki_port=3100,
        prometheus_port=9090,
        grafana_port=3000,
        listen_host="127.0.0.1",
        grafana_listen_host="127.0.0.1",
        storage_dir_setting="",
        loki_grpc_port=9096,
        tempo_query_url="http://127.0.0.1:3200",
        tempo_intake_url="http://127.0.0.1:14318",
        tempo_grpc_port=9095,
    )


def build_launchd_specs(
    *,
    node_name: str,
    node_home: Path,
    legacy_home: Path,
    role: NodeRole,
    include_lgtm: bool = False,
) -> tuple[LaunchdSpec, ...]:
    logs = node_home / "logs"
    binary = otel_collector_binary(node_home, legacy_home)
    active_config = otel_collector_active_config(node_home)
    specs: list[LaunchdSpec] = [
        LaunchdSpec(
            label=f"com.meiva.metaharness.{node_name}.otel-collector",
            program_arguments=(str(binary), "--config", str(active_config)),
            stdout_path=logs / "otel-collector.stdout",
            stderr_path=logs / "otel-collector.stderr",
            environment={},
            working_directory=node_home,
        )
    ]
    if role == "station" or include_lgtm:
        lgtm = _default_lgtm_settings()
        for backend in BACKENDS:
            specs.append(
                LaunchdSpec(
                    label=f"com.meiva.metaharness.{node_name}.{backend}",
                    program_arguments=service_argv(legacy_home, backend, lgtm),
                    stdout_path=logs / f"lgtm-{backend}.stdout",
                    stderr_path=logs / f"lgtm-{backend}.stderr",
                    environment=service_environment(backend),
                    working_directory=legacy_home / "lgtm/native",
                )
            )
    return tuple(specs)


def render_plist_bytes(spec: LaunchdSpec) -> bytes:
    payload: dict[str, object] = {
        "Label": spec.label,
        "ProgramArguments": list(spec.program_arguments),
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(spec.stdout_path),
        "StandardErrorPath": str(spec.stderr_path),
    }
    if spec.environment:
        payload["EnvironmentVariables"] = dict(spec.environment)
    if spec.working_directory is not None:
        payload["WorkingDirectory"] = str(spec.working_directory)
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def write_launchd_plists(specs: Sequence[LaunchdSpec], plist_dir: Path) -> tuple[Path, ...]:
    plist_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for spec in specs:
        dest = plist_dir / f"{spec.label}.plist"
        write_bytes_atomic(dest, render_plist_bytes(spec), mode=0o644, suffix="")
        written.append(dest)
    return tuple(written)


def _run_subprocess(argv: Sequence[str]) -> int:
    completed = subprocess.run(list(argv), check=False)  # noqa: S603 — explicit launchctl argv
    return completed.returncode


def manage_launchd(
    plist_paths: Sequence[Path],
    *,
    action: Literal["load", "unload"],
    uid: int | None = None,
    runner: Runner = _run_subprocess,
) -> dict[str, int]:
    domain = f"gui/{os.getuid() if uid is None else uid}"
    verb = "bootstrap" if action == "load" else "bootout"
    results: dict[str, int] = {}
    for path in plist_paths:
        results[path.stem] = runner(["launchctl", verb, domain, str(path)])
    return results


def probe_readiness(otlp_port: int, metrics_port: int) -> dict[str, object]:
    probe = probe_collector_at(otlp_port)
    pressure = queue_pressure(metrics_port)
    return {
        "ok": probe.alive,
        "otlp_port": otlp_port,
        "detail": probe.detail,
        "metrics_port": metrics_port,
        "queue_pressure": None
        if pressure is None
        else {
            "saturated": list(pressure.saturated),
            "enqueue_failures": dict(pressure.enqueue_failures),
        },
    }


def _build_parser(default_home: Path) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="metaharness_observability",
        description="Render PG-free otel-collector configs, launchd plists, and probe readiness.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    render_cmd = sub.add_parser("render", help="Render PG-free config-active.yaml")
    render_cmd.add_argument("--repo", type=Path, default=DEFAULT_REPO_ROOT)
    render_cmd.add_argument("--node-home", type=Path, required=True)
    render_cmd.add_argument("--node-name", required=True)
    render_cmd.add_argument("--node-host", default="127.0.0.1")
    render_cmd.add_argument("--role", choices=("station", "peer"), default="peer")
    render_cmd.add_argument("--legacy-home", type=Path, default=default_home / ".meiva")
    render_cmd.add_argument("--station-url", default="")
    render_cmd.add_argument("--station-otlp-port", type=int, default=DEFAULT_STATION_OTLP_PORT)
    render_cmd.add_argument("--otlp-port", type=int, default=DEFAULT_OTLP_PORT)
    render_cmd.add_argument("--harness-port", type=int, default=DEFAULT_HARNESS_PORT)
    render_cmd.add_argument("--metrics-port", type=int, default=DEFAULT_METRICS_PORT)
    render_cmd.add_argument("--token", default=None)

    plists_cmd = sub.add_parser("plists", help="Generate/manage launchd plists")
    plists_cmd.add_argument("--node-home", type=Path, required=True)
    plists_cmd.add_argument("--node-name", required=True)
    plists_cmd.add_argument("--role", choices=("station", "peer"), default="peer")
    plists_cmd.add_argument("--legacy-home", type=Path, default=default_home / ".meiva")
    plists_cmd.add_argument("--plist-dir", type=Path, default=default_home / "Library/LaunchAgents")
    plists_cmd.add_argument("--include-lgtm", action="store_true")
    plists_cmd.add_argument("--action", choices=("write", "load", "unload"), default="write")

    probe_cmd = sub.add_parser("probe", help="Verify OTLP readiness via empty trace POST")
    probe_cmd.add_argument("--otlp-port", type=int, default=DEFAULT_OTLP_PORT)
    probe_cmd.add_argument("--metrics-port", type=int, default=DEFAULT_METRICS_PORT)
    return parser


def main(argv: Sequence[str], *, home: Path | None = None) -> int:
    default_home = Path.home() if home is None else home
    args = _build_parser(default_home).parse_args(list(argv))
    if args.command == "render":
        spec = RenderSpec(
            repo=args.repo,
            node_home=args.node_home,
            node_name=args.node_name,
            node_host=args.node_host,
            role=args.role,
            legacy_home=args.legacy_home,
            station_url=args.station_url,
            station_otlp_port=args.station_otlp_port,
            otlp_port=args.otlp_port,
            harness_port=args.harness_port,
            metrics_port=args.metrics_port,
            token=args.token,
        )
        active_path, _ = render_pg_free_config(spec)
        print(json.dumps({"active_config": str(active_path), "role": spec.role}))
        return 0
    if args.command == "plists":
        specs = build_launchd_specs(
            node_name=args.node_name,
            node_home=args.node_home,
            legacy_home=args.legacy_home,
            role=args.role,
            include_lgtm=args.include_lgtm,
        )
        written = write_launchd_plists(specs, args.plist_dir)
        out: dict[str, object] = {"plists": [str(path) for path in written]}
        if args.action in ("load", "unload"):
            out["launchctl"] = manage_launchd(written, action=args.action)
        print(json.dumps(out))
        return 0
    report = probe_readiness(args.otlp_port, args.metrics_port)
    print(json.dumps(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
