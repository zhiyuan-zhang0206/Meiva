from __future__ import annotations

import http.server
import json
import plistlib
import socket
import stat
import threading
from pathlib import Path

import yaml

from base.telemetry.lgtm_local import LgtmSettings
from scripts.host_ops.metaharness_observability import (
    DEFAULT_REPO_ROOT,
    RenderSpec,
    build_launchd_specs,
    main,
    manage_launchd,
    probe_readiness,
    render_lgtm_configs,
    render_pg_free_config,
    write_launchd_plists,
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _render_station(tmp_path: Path) -> tuple[Path, Path, str]:
    node_home = tmp_path / "node-main-mini"
    legacy_home = tmp_path / "legacy-meiva"
    legacy_home.mkdir()
    (legacy_home / ".env").write_text(
        "MEIVA_CLUSTER_SECRET=fixture-cluster-secret-01\n", encoding="utf-8"
    )
    active_path, rendered = render_pg_free_config(
        RenderSpec(
            repo=DEFAULT_REPO_ROOT,
            node_home=node_home,
            node_name="main-mini",
            node_host="10.0.0.10",
            role="station",
            legacy_home=legacy_home,
            otlp_port=4318,
            harness_port=20702,
            metrics_port=8888,
        )
    )
    return node_home, active_path, rendered


def test_render_pg_free_station_config_omits_pg_and_redis_receivers(tmp_path: Path) -> None:
    node_home, active_path, rendered = _render_station(tmp_path)
    assert active_path == node_home / "otel-collector/config-active.yaml"
    assert active_path.is_file()
    receivers = yaml.safe_load(rendered)["receivers"]
    assert "postgresql" not in receivers
    assert "redis" not in receivers
    assert "filelog/pgbouncer" not in receivers
    assert receivers["otlp"]["protocols"]["http"]["endpoint"] == "127.0.0.1:4318"
    harness = receivers["otlp/harness"]["protocols"]["http"]
    assert harness["endpoint"] == "127.0.0.1:20702"
    assert (harness["traces_url_path"], harness["logs_url_path"], harness["metrics_url_path"]) == (
        "/meiva-harness/v1/traces",
        "/meiva-harness/v1/logs",
        "/meiva-harness/v1/metrics",
    )
    assert "host_metrics" in receivers and "prometheus/otelcol" in receivers


def test_render_pg_free_station_config_preserves_filelogs_remote_and_lgtm_exporters(
    tmp_path: Path,
) -> None:
    node_home, _, rendered = _render_station(tmp_path)
    parsed = yaml.safe_load(rendered)
    receivers = parsed["receivers"]
    assert receivers["otlp/remote"]["protocols"]["http"]["endpoint"] == "10.0.0.10:4318"
    assert receivers["filelog/sessions"]["include"] == [
        f"{node_home}/logs/meiva-agent-*-shell-*.out.log"
    ]
    assert receivers["filelog/services"]["include"] == [
        f"{node_home}/logs/*.out.log",
        f"{node_home}/logs/*.log",
        f"{node_home}/logs/*.stdout",
        f"{node_home}/logs/*.stderr",
    ]
    exporters = parsed["exporters"]
    assert exporters["otlphttp/tempo"]["endpoint"] == "http://127.0.0.1:14318"
    assert exporters["otlphttp/loki"]["endpoint"] == "http://127.0.0.1:3100/otlp"
    assert exporters["otlphttp/prometheus"]["endpoint"] == "http://127.0.0.1:9090/api/v1/otlp"


def test_render_pg_free_peer_config_relays_to_station_with_bearer_auth(tmp_path: Path) -> None:
    node_home = tmp_path / "node-macbook"
    legacy_home = tmp_path / "legacy-meiva"
    legacy_home.mkdir()
    (legacy_home / ".env").write_text(
        "MEIVA_CLUSTER_SECRET=fixture-peer-secret-99\nMEIVA_OBSERVABILITY_URL=http://10.0.0.10\n",
        encoding="utf-8",
    )

    _, rendered = render_pg_free_config(
        RenderSpec(
            repo=DEFAULT_REPO_ROOT,
            node_home=node_home,
            node_name="macbook",
            node_host="127.0.0.1",
            role="peer",
            legacy_home=legacy_home,
            station_otlp_port=4319,
        )
    )

    parsed = yaml.safe_load(rendered)
    assert "postgresql" not in parsed["receivers"]
    assert "redis" not in parsed["receivers"]
    for exporter_id in ("otlphttp/tempo", "otlphttp/loki", "otlphttp/prometheus"):
        exporter = parsed["exporters"][exporter_id]
        assert exporter["endpoint"] == "http://10.0.0.10:4319"
        assert exporter["headers"] == {"Authorization": "Bearer fixture-peer-secret-99"}


def test_build_and_write_launchd_plists_for_peer_and_station(tmp_path: Path) -> None:
    node_home = tmp_path / "node-main-mini"
    legacy_home = tmp_path / "legacy-meiva"
    plist_dir = tmp_path / "LaunchAgents"

    peer_specs = build_launchd_specs(
        node_name="macbook", node_home=node_home, legacy_home=legacy_home, role="peer"
    )
    assert [spec.label for spec in peer_specs] == ["com.meiva.metaharness.macbook.otel-collector"]

    station_specs = build_launchd_specs(
        node_name="main-mini", node_home=node_home, legacy_home=legacy_home, role="station"
    )
    assert [spec.label for spec in station_specs] == [
        "com.meiva.metaharness.main-mini.otel-collector",
        "com.meiva.metaharness.main-mini.loki",
        "com.meiva.metaharness.main-mini.prometheus",
        "com.meiva.metaharness.main-mini.tempo",
        "com.meiva.metaharness.main-mini.grafana",
    ]
    written = write_launchd_plists(station_specs, plist_dir)
    assert len(written) == 5
    assert {stat.S_IMODE(path.stat().st_mode) for path in written} == {0o600}
    collector_plist = plistlib.loads(written[0].read_bytes())
    assert collector_plist["Label"] == "com.meiva.metaharness.main-mini.otel-collector"
    assert collector_plist["ProgramArguments"] == [
        str(legacy_home / "otel-collector/otelcol-contrib"),
        "--config",
        str(node_home / "otel-collector/config-active.yaml"),
    ]
    assert collector_plist["KeepAlive"] is True

    calls: list[list[str]] = []
    results = manage_launchd(
        written[:1],
        action="load",
        uid=501,
        runner=lambda argv: (calls.append(list(argv)), 0)[1],
    )
    assert results == {"com.meiva.metaharness.main-mini.otel-collector": 0}
    assert calls == [["launchctl", "bootstrap", "gui/501", str(written[0])]]


def test_probe_readiness_verifies_real_empty_otlp_trace_post() -> None:
    received: list[tuple[str, bytes]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            received.append((self.path, self.rfile.read(length)))
            self.send_response(200)
            self.end_headers()
            _ = self.wfile.write(b"{}")

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    otlp_port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        report = probe_readiness(otlp_port, _free_port())
        assert report["ok"] is True
        assert received == [("/v1/traces", b'{"resourceSpans":[]}')]
        assert (
            main(["probe", "--otlp-port", str(otlp_port), "--metrics-port", str(_free_port())]) == 0
        )
    finally:
        server.shutdown()
        server.server_close()

    down_port = _free_port()
    assert probe_readiness(down_port, _free_port())["ok"] is False
    assert main(["probe", "--otlp-port", str(down_port), "--metrics-port", str(_free_port())]) == 1


def test_cli_render_subcommand_writes_config_active_yaml(tmp_path: Path) -> None:
    node_home = tmp_path / "node-studio"
    legacy_home = tmp_path / "legacy"
    legacy_home.mkdir()
    exit_code = main(
        [
            "render",
            "--repo",
            str(DEFAULT_REPO_ROOT),
            "--node-home",
            str(node_home),
            "--node-name",
            "macstudio",
            "--role",
            "station",
            "--legacy-home",
            str(legacy_home),
            "--token",
            "cli-tok-1",
        ],
        home=tmp_path,
    )
    assert exit_code == 0
    active = node_home / "otel-collector/config-active.yaml"
    assert active.is_file()
    parsed = yaml.safe_load(active.read_text(encoding="utf-8"))
    assert "postgresql" not in parsed["receivers"]
    assert "redis" not in parsed["receivers"]
    assert json.loads(json.dumps(parsed["receivers"]["otlp"]["protocols"]["http"])) == {
        "endpoint": "127.0.0.1:4318"
    }
    assert (node_home / "otel/prometheus.yml").is_file()
    assert (node_home / "otel/grafana/grafana.ini").is_file()


def _lgtm_cutover_spec(tmp_path: Path) -> RenderSpec:
    node_home = tmp_path / "cutover-node-home"
    legacy_home = tmp_path / "legacy-meiva"
    (legacy_home / "lgtm/native/grafana-home/bin").mkdir(parents=True)
    (legacy_home / "lgtm/native/grafana-home/bin/grafana").write_text(
        "#!/bin/sh\n", encoding="utf-8"
    )
    return RenderSpec(
        repo=DEFAULT_REPO_ROOT,
        node_home=node_home,
        node_name="laptop-air",
        node_host="127.0.0.1",
        role="peer",
        legacy_home=legacy_home,
        include_lgtm=True,
        metrics_port=8888,
        prometheus_port=59090,
        grafana_port=53003,
        agent_host_metrics_port=18100,
    )


def _assert_rendered_file_clean(path: Path) -> str:
    assert path.is_file(), f"missing rendered LGTM file: {path}"
    text = path.read_text(encoding="utf-8")
    non_comment = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "{{" not in non_comment
    return text


def test_render_lgtm_prometheus_config_and_dry_run_under_node_otel_dir(tmp_path: Path) -> None:
    spec = _lgtm_cutover_spec(tmp_path)
    dry_paths = render_lgtm_configs(spec, dry_run=True)
    assert dry_paths.prometheus_config == spec.node_home / "otel/prometheus.yml"
    assert not dry_paths.prometheus_config.exists()

    rendered = render_lgtm_configs(spec)
    assert rendered.otel_dir == spec.node_home / "otel"
    _assert_rendered_file_clean(rendered.loki_config)
    _assert_rendered_file_clean(rendered.tempo_config)
    prom_text = _assert_rendered_file_clean(rendered.prometheus_config)

    prom_cfg = yaml.safe_load(prom_text)
    jobs = {job["job_name"]: job for job in prom_cfg["scrape_configs"]}
    assert not ({"postgres_exporter", "redis_exporter", "postgresql", "redis"} & set(jobs))
    assert jobs["prometheus"]["static_configs"] == [{"targets": ["127.0.0.1:59090"]}]
    assert jobs["grafana"]["static_configs"] == [{"targets": ["127.0.0.1:53003"]}]
    assert jobs["otel-collector"]["static_configs"] == [{"targets": ["127.0.0.1:8888"]}]
    assert jobs["agent-host"]["static_configs"] == [{"targets": ["127.0.0.1:18100"]}]


def test_render_lgtm_grafana_ini_provisioning_and_run_script_under_node_otel_dir(
    tmp_path: Path,
) -> None:
    spec = _lgtm_cutover_spec(tmp_path)
    rendered = render_lgtm_configs(spec)
    grafana_ini = _assert_rendered_file_clean(rendered.grafana_ini)
    runtime_env = _assert_rendered_file_clean(rendered.grafana_runtime_env)
    run_sh = _assert_rendered_file_clean(rendered.grafana_run_script)
    ds_text = _assert_rendered_file_clean(rendered.grafana_datasources)
    _assert_rendered_file_clean(rendered.grafana_dashboards)

    node_home = spec.node_home
    assert "http_port = 53003" in grafana_ini
    assert f"data = {node_home / 'otel/grafana/data'}" in grafana_ini
    assert f"logs = {node_home / 'otel/grafana/logs'}" in grafana_ini
    assert f"plugins = {node_home / 'otel/grafana/data/plugins'}" in grafana_ini
    assert f"provisioning = {node_home / 'otel/grafana/provisioning'}" in grafana_ini

    ds_cfg = yaml.safe_load(ds_text)
    assert {ds["type"] for ds in ds_cfg["datasources"]} == {"tempo", "loki", "prometheus"}
    assert "MEIVA_TELEMETRY_PROMETHEUS_URL=http://127.0.0.1:59090" in runtime_env
    assert (
        f"GRAFANA_PROVISIONING_PATH={node_home / 'otel/grafana/provisioning/dashboards'}"
        in runtime_env
    )
    assert stat.S_IMODE(rendered.grafana_run_script.stat().st_mode) == 0o755
    assert str(rendered.grafana_ini) in run_sh
    assert str(rendered.grafana_runtime_env) in run_sh
    assert str((spec.legacy_home / "lgtm/native/grafana-home").resolve()) in run_sh


def test_lgtm_launchd_specs_and_cli_dry_run_resolve_node_otel_paths(tmp_path: Path) -> None:
    node_home = tmp_path / "cutover-air"
    legacy_home = tmp_path / "legacy-meiva"
    legacy_home.mkdir()

    lgtm = LgtmSettings(
        loki_port=3100,
        prometheus_port=59090,
        grafana_port=53003,
        listen_host="127.0.0.1",
        grafana_listen_host="127.0.0.1",
        storage_dir_setting="",
        loki_grpc_port=9096,
        tempo_query_url="http://127.0.0.1:3200",
        tempo_intake_url="http://127.0.0.1:14318",
        tempo_grpc_port=9095,
    )
    specs = build_launchd_specs(
        node_name="laptop-air",
        node_home=node_home,
        legacy_home=legacy_home,
        role="peer",
        include_lgtm=True,
        lgtm=lgtm,
    )
    by_label = {spec.label: spec for spec in specs}
    prom_spec = by_label["com.meiva.metaharness.laptop-air.prometheus"]
    grafana_spec = by_label["com.meiva.metaharness.laptop-air.grafana"]

    assert f"--config.file={node_home / 'otel/prometheus.yml'}" in prom_spec.program_arguments
    assert "--web.listen-address=127.0.0.1:59090" in prom_spec.program_arguments
    assert prom_spec.working_directory == node_home / "otel"
    assert grafana_spec.program_arguments == (str(node_home / "otel/grafana/run.sh"),)
    assert grafana_spec.working_directory == node_home / "otel"

    exit_code = main(
        [
            "render",
            "--repo",
            str(DEFAULT_REPO_ROOT),
            "--node-home",
            str(node_home),
            "--node-name",
            "laptop-air",
            "--role",
            "peer",
            "--legacy-home",
            str(legacy_home),
            "--lgtm",
            "--prometheus-port",
            "59090",
            "--grafana-port",
            "53003",
            "--dry-run",
        ],
        home=tmp_path,
    )
    assert exit_code == 0
    assert not (node_home / "otel/prometheus.yml").exists()
