from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeGuard

import yaml

from base.cluster.machine import MachineRoles
from base.config.domains.observability.settings import ObservabilitySettings
from base.deploy.release.collector import plan as collector_plan
from base.host.atomic_io import write_bytes_atomic
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.db_authority.unit import telemetry_bearer
from base.paths import otel_collector_active_config, otel_collector_config, otel_collector_dir
from base.telemetry.lgtm_local import (
    BACKENDS,
    NATIVE_SERVICES,
    LgtmSettings,
    service_environment,
)
from cli.commands.observability.inputs import CollectorSettings
from cli.commands.observability.otel_collector import generate_config
from cli.commands.observability.plans.lgtm.render import NativeRenderValues, render_config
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
DEFAULT_LOKI_PORT = 3100
DEFAULT_LOKI_GRPC_PORT = 9096
DEFAULT_PROMETHEUS_PORT = 9090
DEFAULT_GRAFANA_PORT = 3000
DEFAULT_TEMPO_HTTP_PORT = 3200
DEFAULT_TEMPO_OTLP_PORT = 14318
DEFAULT_TEMPO_GRPC_PORT = 9095
DEFAULT_LISTEN_HOST = "127.0.0.1"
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
    include_lgtm: bool = False
    listen_host: str = DEFAULT_LISTEN_HOST
    grafana_listen_host: str = DEFAULT_LISTEN_HOST
    loki_port: int = DEFAULT_LOKI_PORT
    loki_grpc_port: int = DEFAULT_LOKI_GRPC_PORT
    prometheus_port: int = DEFAULT_PROMETHEUS_PORT
    grafana_port: int = DEFAULT_GRAFANA_PORT
    tempo_http_port: int = DEFAULT_TEMPO_HTTP_PORT
    tempo_otlp_port: int = DEFAULT_TEMPO_OTLP_PORT
    tempo_grpc_port: int = DEFAULT_TEMPO_GRPC_PORT
    agent_host_metrics_port: int | None = None
    lgtm_storage_dir: Path | None = None


@dataclass(frozen=True)
class RenderedLgtmPaths:
    otel_dir: Path
    loki_config: Path
    prometheus_config: Path
    tempo_config: Path
    grafana_ini: Path
    grafana_runtime_env: Path
    grafana_run_script: Path
    grafana_provisioning_dir: Path
    grafana_datasources: Path
    grafana_dashboards: Path
    storage_dir: Path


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


def _loopback_for_listen(host: str) -> str:
    stripped = host.strip().removeprefix("[").removesuffix("]")
    return {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(stripped, stripped or "127.0.0.1")  # noqa: S104


def _default_collector_settings(spec: RenderSpec, *, station_url: str) -> CollectorSettings:
    dial_host = _loopback_for_listen(spec.listen_host)
    grafana_dial_host = _loopback_for_listen(spec.grafana_listen_host)
    obs = ObservabilityConfig(
        observability_url=station_url if spec.role == "peer" else "",
        observability_otlp_port=spec.station_otlp_port,
        telemetry_otlp_enabled=True,
        telemetry_otlp_port=spec.otlp_port,
        harness_otlp_port=spec.harness_port,
        gateway_otlp_endpoint="",
        telemetry_tempo_endpoint=f"http://{dial_host}:{spec.tempo_otlp_port}",
        telemetry_tempo_query_url=f"http://{dial_host}:{spec.tempo_http_port}",
        telemetry_loki_url=f"http://{dial_host}:{spec.loki_port}",
        telemetry_prometheus_url=f"http://{dial_host}:{spec.prometheus_port}",
        telemetry_grafana_url=f"http://{grafana_dial_host}:{spec.grafana_port}",
        lgtm_listen_host=spec.listen_host,
        lgtm_grafana_listen_host=spec.grafana_listen_host,
        lgtm_loki_port=spec.loki_port,
        lgtm_loki_grpc_port=spec.loki_grpc_port,
        lgtm_grafana_port=spec.grafana_port,
        otel_collector_metrics_port=spec.metrics_port,
        lgtm_tempo_grpc_port=spec.tempo_grpc_port,
        lgtm_tempo_retention_hours=168,
        lgtm_storage_dir=str(spec.lgtm_storage_dir) if spec.lgtm_storage_dir else "",
    )
    plane = DataPlaneInputs(db_url="", redis_url="", redis_admin_password="", is_remote=False)
    defaults = ObservabilitySettings()
    download = collector_plan.DownloadLimits(
        total_budget_s=defaults.otel_collector_download_budget_s,
        socket_timeout_s=defaults.otel_collector_download_socket_timeout_s,
        attempts=defaults.otel_collector_download_attempts,
        retry_backoff_s=defaults.otel_collector_download_retry_backoff_s,
        progress_interval_s=defaults.otel_collector_download_progress_interval_s,
    )
    return CollectorSettings(observability=obs, data_plane=plane, download=download)


def _roles_for(role: NodeRole) -> MachineRoles:
    if role == "station":
        return frozenset({"observability-station"})
    return frozenset({"gateway"})


def render_pg_free_config(spec: RenderSpec, *, dry_run: bool = False) -> tuple[Path, str]:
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
    active_path = otel_collector_active_config(spec.node_home)
    if dry_run:
        return active_path, rendered
    dest_dir = otel_collector_dir(spec.node_home)
    dest_dir.mkdir(parents=True, exist_ok=True)
    (spec.node_home / "logs").mkdir(parents=True, exist_ok=True)
    encoded = rendered.encode("utf-8")
    write_bytes_atomic(otel_collector_config(spec.node_home), encoded, mode=0o600, suffix="")
    write_bytes_atomic(active_path, encoded, mode=0o600, suffix="")
    return active_path, rendered


def otel_lgtm_dir(node_home: Path) -> Path:
    return node_home / "otel"


def _resolve_lgtm_binary(node_home: Path, legacy_home: Path, backend: str) -> Path:
    relative = NATIVE_SERVICES[backend].binary_path
    local_bin = (node_home / "lgtm/native" / relative).resolve()
    if local_bin.is_file():
        return local_bin
    return (legacy_home / "lgtm/native" / relative).resolve()


def _resolve_grafana_home(node_home: Path, legacy_home: Path) -> Path:
    local_home = (node_home / "lgtm/native/grafana-home").resolve()
    if (local_home / "bin/grafana").is_file():
        return local_home
    return (legacy_home / "lgtm/native/grafana-home").resolve()


_PLACEHOLDER_RE = re.compile(r"\{\{[A-Za-z0-9_]+\}\}")


def _assert_no_unresolved_placeholders(name: str, content: str) -> None:
    for line in content.splitlines():
        if line.lstrip().startswith("#"):
            continue
        if match := _PLACEHOLDER_RE.search(line):
            raise ValueError(f"Unresolved template placeholder {match.group(0)} in {name}")


def _is_object_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _load_yaml_mapping(text: str, name: str) -> dict[str, object]:
    raw = object_of(yaml.safe_load, text)
    if not is_object_dict(raw):
        raise TypeError(f"{name} did not parse to a mapping")
    return dict(raw)


def _render_pg_free_prometheus_yaml(spec: RenderSpec, values: NativeRenderValues) -> str:
    template_path = spec.repo / "deploy/lgtm/native/config/prometheus.yml"
    base_rendered = render_config(
        "prometheus.yml", template_path.read_text(encoding="utf-8"), values
    )
    _assert_no_unresolved_placeholders("prometheus.yml", base_rendered)
    parsed = _load_yaml_mapping(base_rendered, "prometheus.yml")
    raw_jobs = parsed.get("scrape_configs")
    dead_jobs = {"postgres_exporter", "redis_exporter", "postgresql", "redis"}
    filtered_jobs: list[dict[str, object]] = [
        dict(item)
        for item in (raw_jobs if _is_object_list(raw_jobs) else [])
        if is_object_dict(item) and str(item.get("job_name", "")) not in dead_jobs
    ]
    existing_names = {str(job.get("job_name", "")) for job in filtered_jobs}
    for job_name, port in (
        ("otel-collector", spec.metrics_port),
        ("agent-host", spec.agent_host_metrics_port),
    ):
        if port is not None and job_name not in existing_names:
            filtered_jobs.append(
                {"job_name": job_name, "static_configs": [{"targets": [f"127.0.0.1:{port}"]}]}
            )
    parsed["scrape_configs"] = filtered_jobs
    return yaml.safe_dump(parsed, sort_keys=False)


def _render_grafana_ini(spec: RenderSpec, values: NativeRenderValues, grafana_dir: Path) -> str:
    template_path = spec.repo / "deploy/lgtm/native/config/grafana.ini"
    rendered = render_config("grafana.ini", template_path.read_text(encoding="utf-8"), values)
    overrides = {
        "data = ": f"data = {grafana_dir / 'data'}",
        "logs = ": f"logs = {grafana_dir / 'logs'}",
        "plugins = ": f"plugins = {grafana_dir / 'data/plugins'}",
        "provisioning = ": f"provisioning = {grafana_dir / 'provisioning'}",
    }
    lines = [
        next((rep for prefix, rep in overrides.items() if line.startswith(prefix)), line)
        for line in rendered.splitlines()
    ]
    result = "\n".join(lines) + "\n"
    _assert_no_unresolved_placeholders("grafana.ini", result)
    return result


def _render_pg_free_datasources_yaml(repo: Path) -> str:
    src = repo / "deploy/lgtm/config/grafana/provisioning/datasources/datasources.yml"
    parsed = _load_yaml_mapping(src.read_text(encoding="utf-8"), "datasources.yml")
    raw_sources = parsed.get("datasources")
    if _is_object_list(raw_sources):
        parsed["datasources"] = [
            item
            for item in raw_sources
            if not (is_object_dict(item) and str(item.get("type", "")).lower() == "postgres")
        ]
    return yaml.safe_dump(parsed, sort_keys=False)


def _render_grafana_run_script(*, spec: RenderSpec, grafana_dir: Path, grafana_home: Path) -> str:
    node_pw = shlex.quote(str(spec.node_home / "lgtm/native/grafana/admin_password"))
    legacy_pw = shlex.quote(str(spec.legacy_home / "lgtm/native/grafana/admin_password"))
    repo_env = shlex.quote(str(spec.repo / "deploy/lgtm/.env"))
    runtime_env = shlex.quote(str(grafana_dir / "runtime.env"))
    grafana_ini = shlex.quote(str(grafana_dir / "grafana.ini"))
    grafana_bin = shlex.quote(str(grafana_home / "bin/grafana"))
    homepath = shlex.quote(str(grafana_home))
    return (
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        f'if [[ -f {node_pw} ]]; then export GRAFANA_ADMIN_PASSWORD="$(<{node_pw})"\n'
        f'elif [[ -f {legacy_pw} ]]; then export GRAFANA_ADMIN_PASSWORD="$(<{legacy_pw})"\nfi\n'
        f"set -a\nif [ -f {repo_env} ]; then . {repo_env}; fi\n"
        f'export GRAFANA_ROOT_URL="${{GRAFANA_ROOT_URL:-http://localhost:{spec.grafana_port}}}"\n'
        f". {runtime_env}\nset +a\n"
        f"exec {grafana_bin} server --config {grafana_ini} --homepath {homepath}\n"
    )


def render_lgtm_configs(spec: RenderSpec, *, dry_run: bool = False) -> RenderedLgtmPaths:
    otel_dir = otel_lgtm_dir(spec.node_home)
    storage_dir = (
        spec.lgtm_storage_dir.expanduser().resolve() if spec.lgtm_storage_dir else otel_dir / "data"
    )
    grafana_dir = otel_dir / "grafana"
    provisioning_dir = grafana_dir / "provisioning"
    dial_host = _loopback_for_listen(spec.listen_host)
    grafana_dial_host = _loopback_for_listen(spec.grafana_listen_host)
    values = NativeRenderValues(
        meiva_home=str(spec.node_home),
        storage_dir=str(storage_dir),
        provisioning_path=str(provisioning_dir),
        repo=str(spec.repo),
        tempo_query_url=f"http://{dial_host}:{spec.tempo_http_port}",
        tempo_http_port=spec.tempo_http_port,
        tempo_otlp_port=spec.tempo_otlp_port,
        tempo_grpc_port=spec.tempo_grpc_port,
        tempo_retention_hours=168,
        loki_url=f"http://{dial_host}:{spec.loki_port}",
        prometheus_url=f"http://{dial_host}:{spec.prometheus_port}",
        pg_url="",
        alerts_webhook_url="",
        alerts_webhook_token="",
        telemetry_loki_url=f"http://{dial_host}:{spec.loki_port}",
        telemetry_prometheus_url=f"http://{dial_host}:{spec.prometheus_port}",
        telemetry_grafana_url=f"http://{grafana_dial_host}:{spec.grafana_port}",
        listen_host=spec.listen_host,
        grafana_listen_host=spec.grafana_listen_host,
        loki_port=spec.loki_port,
        loki_grpc_port=spec.loki_grpc_port,
        grafana_port=spec.grafana_port,
    )

    templates_root = spec.repo / "deploy/lgtm/native/config"
    loki_yaml, tempo_yaml, runtime_env = (
        render_config(name, (templates_root / name).read_text(encoding="utf-8"), values)
        for name in ("loki.yaml", "tempo.yaml", "runtime.env")
    )
    for name, content in (
        ("loki.yaml", loki_yaml),
        ("tempo.yaml", tempo_yaml),
        ("runtime.env", runtime_env),
    ):
        _assert_no_unresolved_placeholders(name, content)
    prometheus_yaml = _render_pg_free_prometheus_yaml(spec, values)
    grafana_ini = _render_grafana_ini(spec, values, grafana_dir)
    datasources_yaml = _render_pg_free_datasources_yaml(spec.repo)
    dashboards_src = spec.repo / "deploy/lgtm/config/grafana/provisioning/dashboards/dashboards.yml"
    dashboards_yaml = dashboards_src.read_text(encoding="utf-8")
    grafana_home = _resolve_grafana_home(spec.node_home, spec.legacy_home)
    run_script = _render_grafana_run_script(
        spec=spec, grafana_dir=grafana_dir, grafana_home=grafana_home
    )

    paths = RenderedLgtmPaths(
        otel_dir=otel_dir,
        loki_config=otel_dir / "loki.yaml",
        prometheus_config=otel_dir / "prometheus.yml",
        tempo_config=otel_dir / "tempo.yaml",
        grafana_ini=grafana_dir / "grafana.ini",
        grafana_runtime_env=grafana_dir / "runtime.env",
        grafana_run_script=grafana_dir / "run.sh",
        grafana_provisioning_dir=provisioning_dir,
        grafana_datasources=provisioning_dir / "datasources/datasources.yml",
        grafana_dashboards=provisioning_dir / "dashboards/dashboards.yml",
        storage_dir=storage_dir,
    )
    if dry_run:
        return paths

    for directory in (
        otel_dir,
        storage_dir / "prom",
        storage_dir / "loki",
        storage_dir / "tempo",
        grafana_dir / "data/plugins",
        grafana_dir / "logs",
        *(provisioning_dir / sub for sub in ("datasources", "dashboards", "alerting")),
    ):
        directory.mkdir(parents=True, exist_ok=True)

    for dest, text, mode in (
        (paths.loki_config, loki_yaml, 0o644),
        (paths.prometheus_config, prometheus_yaml, 0o644),
        (paths.tempo_config, tempo_yaml, 0o644),
        (paths.grafana_ini, grafana_ini, 0o644),
        (paths.grafana_runtime_env, runtime_env, 0o600),
        (paths.grafana_run_script, run_script, 0o755),
        (paths.grafana_datasources, datasources_yaml, 0o644),
        (paths.grafana_dashboards, dashboards_yaml, 0o644),
    ):
        write_bytes_atomic(dest, text.encode("utf-8"), mode=mode, suffix="")
    main_dashboard_src = (
        spec.repo / "deploy/lgtm/config/grafana/provisioning/dashboards/meiva-ops-main.json"
    )
    if main_dashboard_src.is_file():
        dest = provisioning_dir / "dashboards/meiva-ops-main.json"
        write_bytes_atomic(dest, main_dashboard_src.read_bytes(), mode=0o644, suffix="")
    return paths


def otel_collector_binary(node_home: Path, legacy_home: Path) -> Path:
    local_bin = otel_collector_dir(node_home) / collector_plan.BINARY_NAME
    if local_bin.is_file():
        return local_bin
    return otel_collector_dir(legacy_home) / collector_plan.BINARY_NAME


def _default_lgtm_settings() -> LgtmSettings:
    return LgtmSettings(
        DEFAULT_LOKI_PORT,
        DEFAULT_PROMETHEUS_PORT,
        DEFAULT_GRAFANA_PORT,
        DEFAULT_LISTEN_HOST,
        DEFAULT_LISTEN_HOST,
        "",
        DEFAULT_LOKI_GRPC_PORT,
        f"http://{DEFAULT_LISTEN_HOST}:{DEFAULT_TEMPO_HTTP_PORT}",
        f"http://{DEFAULT_LISTEN_HOST}:{DEFAULT_TEMPO_OTLP_PORT}",
        DEFAULT_TEMPO_GRPC_PORT,
    )


def _lgtm_backend_argv(
    *,
    node_home: Path,
    legacy_home: Path,
    backend: str,
    lgtm: LgtmSettings,
) -> tuple[str, ...]:
    otel_dir = otel_lgtm_dir(node_home)
    configured = lgtm.storage_dir_setting.strip()
    storage_dir = Path(configured).expanduser().resolve() if configured else otel_dir / "data"
    if backend == "grafana":
        return (str(otel_dir / "grafana/run.sh"),)
    binary = _resolve_lgtm_binary(node_home, legacy_home, backend)
    if backend == "loki":
        return (str(binary), f"-config.file={otel_dir / 'loki.yaml'}")
    if backend == "tempo":
        return (str(binary), f"-config.file={otel_dir / 'tempo.yaml'}")
    return (
        str(binary),
        f"--config.file={otel_dir / 'prometheus.yml'}",
        f"--storage.tsdb.path={storage_dir / 'prom'}",
        "--storage.tsdb.retention.time=7d",
        "--storage.tsdb.retention.size=8GB",
        "--web.enable-otlp-receiver",
        f"--web.listen-address={lgtm.listen_host}:{lgtm.prometheus_port}",
    )


def build_launchd_specs(
    *,
    node_name: str,
    node_home: Path,
    legacy_home: Path,
    role: NodeRole,
    include_lgtm: bool = False,
    lgtm: LgtmSettings | None = None,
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
        resolved_lgtm = _default_lgtm_settings() if lgtm is None else lgtm
        otel_dir = otel_lgtm_dir(node_home)
        for backend in BACKENDS:
            specs.append(
                LaunchdSpec(
                    label=f"com.meiva.metaharness.{node_name}.{backend}",
                    program_arguments=_lgtm_backend_argv(
                        node_home=node_home,
                        legacy_home=legacy_home,
                        backend=backend,
                        lgtm=resolved_lgtm,
                    ),
                    stdout_path=logs / f"lgtm-{backend}.stdout",
                    stderr_path=logs / f"lgtm-{backend}.stderr",
                    environment=service_environment(backend),
                    working_directory=otel_dir,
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


def _add_node_and_lgtm_args(cmd: argparse.ArgumentParser, default_home: Path) -> None:
    cmd.add_argument("--node-home", type=Path, required=True)
    cmd.add_argument("--node-name", required=True)
    cmd.add_argument("--role", choices=("station", "peer"), default="peer")
    cmd.add_argument("--legacy-home", type=Path, default=default_home / ".meiva")
    cmd.add_argument("--lgtm", "--include-lgtm", dest="include_lgtm", action="store_true")
    cmd.add_argument("--listen-host", default=DEFAULT_LISTEN_HOST)
    cmd.add_argument("--grafana-listen-host", default=DEFAULT_LISTEN_HOST)
    for flag, default in (
        ("--loki-port", DEFAULT_LOKI_PORT),
        ("--loki-grpc-port", DEFAULT_LOKI_GRPC_PORT),
        ("--prometheus-port", DEFAULT_PROMETHEUS_PORT),
        ("--grafana-port", DEFAULT_GRAFANA_PORT),
        ("--tempo-http-port", DEFAULT_TEMPO_HTTP_PORT),
        ("--tempo-otlp-port", DEFAULT_TEMPO_OTLP_PORT),
        ("--tempo-grpc-port", DEFAULT_TEMPO_GRPC_PORT),
    ):
        cmd.add_argument(flag, type=int, default=default)
    cmd.add_argument("--lgtm-storage-dir", type=Path, default=None)


def _build_parser(default_home: Path) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="metaharness_observability",
        description="Render PG-free otel-collector configs, launchd plists, and probe readiness.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    render_cmd = sub.add_parser("render", help="Render PG-free config-active.yaml")
    render_cmd.add_argument("--repo", type=Path, default=DEFAULT_REPO_ROOT)
    render_cmd.add_argument("--node-host", default="127.0.0.1")
    render_cmd.add_argument("--station-url", default="")
    for flag, default in (
        ("--station-otlp-port", DEFAULT_STATION_OTLP_PORT),
        ("--otlp-port", DEFAULT_OTLP_PORT),
        ("--harness-port", DEFAULT_HARNESS_PORT),
        ("--metrics-port", DEFAULT_METRICS_PORT),
    ):
        render_cmd.add_argument(flag, type=int, default=default)
    render_cmd.add_argument("--token", default=None)
    render_cmd.add_argument("--agent-host-metrics-port", type=int, default=None)
    render_cmd.add_argument("--dry-run", action="store_true")
    _add_node_and_lgtm_args(render_cmd, default_home)

    plists_cmd = sub.add_parser("plists", help="Generate/manage launchd plists")
    plists_cmd.add_argument("--plist-dir", type=Path, default=default_home / "Library/LaunchAgents")
    plists_cmd.add_argument("--action", choices=("write", "load", "unload"), default="write")
    _add_node_and_lgtm_args(plists_cmd, default_home)

    probe_cmd = sub.add_parser("probe", help="Verify OTLP readiness via empty trace POST")
    probe_cmd.add_argument("--otlp-port", type=int, default=DEFAULT_OTLP_PORT)
    probe_cmd.add_argument("--metrics-port", type=int, default=DEFAULT_METRICS_PORT)
    return parser


class _CliArgs(argparse.Namespace):
    command: str = ""
    repo: Path = DEFAULT_REPO_ROOT
    node_home: Path = DEFAULT_REPO_ROOT
    node_name: str = ""
    node_host: str = "127.0.0.1"
    role: NodeRole = "peer"
    legacy_home: Path = DEFAULT_REPO_ROOT
    station_url: str = ""
    station_otlp_port: int = DEFAULT_STATION_OTLP_PORT
    otlp_port: int = DEFAULT_OTLP_PORT
    harness_port: int = DEFAULT_HARNESS_PORT
    metrics_port: int = DEFAULT_METRICS_PORT
    token: str | None = None
    include_lgtm: bool = False
    listen_host: str = DEFAULT_LISTEN_HOST
    grafana_listen_host: str = DEFAULT_LISTEN_HOST
    loki_port: int = DEFAULT_LOKI_PORT
    loki_grpc_port: int = DEFAULT_LOKI_GRPC_PORT
    prometheus_port: int = DEFAULT_PROMETHEUS_PORT
    grafana_port: int = DEFAULT_GRAFANA_PORT
    tempo_http_port: int = DEFAULT_TEMPO_HTTP_PORT
    tempo_otlp_port: int = DEFAULT_TEMPO_OTLP_PORT
    tempo_grpc_port: int = DEFAULT_TEMPO_GRPC_PORT
    agent_host_metrics_port: int | None = None
    lgtm_storage_dir: Path | None = None
    dry_run: bool = False
    plist_dir: Path = DEFAULT_REPO_ROOT
    action: Literal["write", "load", "unload"] = "write"


def main(argv: Sequence[str], *, home: Path | None = None) -> int:
    default_home = Path.home() if home is None else home
    args = _build_parser(default_home).parse_args(list(argv), namespace=_CliArgs())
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
            include_lgtm=args.include_lgtm,
            listen_host=args.listen_host,
            grafana_listen_host=args.grafana_listen_host,
            loki_port=args.loki_port,
            loki_grpc_port=args.loki_grpc_port,
            prometheus_port=args.prometheus_port,
            grafana_port=args.grafana_port,
            tempo_http_port=args.tempo_http_port,
            tempo_otlp_port=args.tempo_otlp_port,
            tempo_grpc_port=args.tempo_grpc_port,
            agent_host_metrics_port=args.agent_host_metrics_port,
            lgtm_storage_dir=args.lgtm_storage_dir,
        )
        active_path, _ = render_pg_free_config(spec, dry_run=args.dry_run)
        result: dict[str, object] = {
            "active_config": str(active_path),
            "role": spec.role,
            "dry_run": args.dry_run,
        }
        if spec.role == "station" or spec.include_lgtm:
            lp = render_lgtm_configs(spec, dry_run=args.dry_run)
            result["lgtm"] = {
                "otel_dir": str(lp.otel_dir),
                "loki_config": str(lp.loki_config),
                "prometheus_config": str(lp.prometheus_config),
                "tempo_config": str(lp.tempo_config),
                "grafana_ini": str(lp.grafana_ini),
                "grafana_runtime_env": str(lp.grafana_runtime_env),
                "grafana_run_script": str(lp.grafana_run_script),
                "grafana_provisioning_dir": str(lp.grafana_provisioning_dir),
                "grafana_datasources": str(lp.grafana_datasources),
                "grafana_dashboards": str(lp.grafana_dashboards),
            }
        print(json.dumps(result))
        return 0
    if args.command == "plists":
        dial_host = _loopback_for_listen(args.listen_host)
        lgtm = LgtmSettings(
            args.loki_port,
            args.prometheus_port,
            args.grafana_port,
            args.listen_host,
            args.grafana_listen_host,
            str(args.lgtm_storage_dir) if args.lgtm_storage_dir else "",
            args.loki_grpc_port,
            f"http://{dial_host}:{args.tempo_http_port}",
            f"http://{dial_host}:{args.tempo_otlp_port}",
            args.tempo_grpc_port,
        )
        specs = build_launchd_specs(
            node_name=args.node_name,
            node_home=args.node_home,
            legacy_home=args.legacy_home,
            role=args.role,
            include_lgtm=args.include_lgtm,
            lgtm=lgtm,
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
