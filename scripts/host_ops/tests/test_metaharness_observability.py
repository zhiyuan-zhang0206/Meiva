from __future__ import annotations

import http.server
import json
import plistlib
import socket
import threading
from pathlib import Path

import yaml

from scripts.host_ops.metaharness_observability import (
    DEFAULT_REPO_ROOT,
    RenderSpec,
    build_launchd_specs,
    main,
    manage_launchd,
    probe_readiness,
    render_pg_free_config,
    write_launchd_plists,
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _render_station(tmp_path: Path) -> tuple[Path, Path, str]:
    node_home = tmp_path / "node-macmini"
    legacy_home = tmp_path / "legacy-meiva"
    legacy_home.mkdir()
    (legacy_home / ".env").write_text(
        "MEIVA_CLUSTER_SECRET=test-cluster-secret-01\n", encoding="utf-8"
    )
    active_path, rendered = render_pg_free_config(
        RenderSpec(
            repo=DEFAULT_REPO_ROOT,
            node_home=node_home,
            node_name="macmini",
            node_host="100.64.0.10",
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
    assert receivers["otlp/remote"]["protocols"]["http"]["endpoint"] == "100.64.0.10:4318"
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
        "MEIVA_CLUSTER_SECRET=peer-secret-99\nMEIVA_OBSERVABILITY_URL=http://100.64.0.10\n",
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
        assert exporter["endpoint"] == "http://100.64.0.10:4319"
        assert exporter["headers"] == {"Authorization": "Bearer peer-secret-99"}


def test_build_and_write_launchd_plists_for_peer_and_station(tmp_path: Path) -> None:
    node_home = tmp_path / "node-macmini"
    legacy_home = tmp_path / "legacy-meiva"
    plist_dir = tmp_path / "LaunchAgents"

    peer_specs = build_launchd_specs(
        node_name="macbook", node_home=node_home, legacy_home=legacy_home, role="peer"
    )
    assert [spec.label for spec in peer_specs] == ["com.meiva.metaharness.macbook.otel-collector"]

    station_specs = build_launchd_specs(
        node_name="macmini", node_home=node_home, legacy_home=legacy_home, role="station"
    )
    assert [spec.label for spec in station_specs] == [
        "com.meiva.metaharness.macmini.otel-collector",
        "com.meiva.metaharness.macmini.loki",
        "com.meiva.metaharness.macmini.prometheus",
        "com.meiva.metaharness.macmini.tempo",
        "com.meiva.metaharness.macmini.grafana",
    ]
    written = write_launchd_plists(station_specs, plist_dir)
    assert len(written) == 5
    collector_plist = plistlib.loads(written[0].read_bytes())
    assert collector_plist["Label"] == "com.meiva.metaharness.macmini.otel-collector"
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
    assert results == {"com.meiva.metaharness.macmini.otel-collector": 0}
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
