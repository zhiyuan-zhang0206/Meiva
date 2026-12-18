from __future__ import annotations

import plistlib
import shlex
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from scripts.host_ops.host_deploy.cutover_bootstrap import (
    Ops,
    SidecarPlan,
    apply_target,
    plan_target,
    unit_args,
)
from scripts.host_ops.host_deploy.fleet_config import FleetHostTarget
from scripts.host_ops.host_deploy.fleet_services import (
    FleetServices,
    memory_args,
    parse_services,
    wanted_kinds,
)
from scripts.host_ops.host_deploy.sidecar_units import desktop_launch_args, lgtm_refusal
from services.agent_runner.host_deploy.plist import BINARY_KINDS, render_sidecar_plist
from services.entrypoints.binary_exec import resolve_binary

_REV = "a" * 64
_OBJ = TypeAdapter(dict[str, object])
_HOSTS = {"air", "mini", "studio"}
_RAW: dict[str, object] = {
    "lgtm_host": "air",
    "memory": {
        "search_host": "air",
        "indexer_host": "air",
        "embeddinggemma": {
            "host": "mini",
            "address": "mini.tailnet",
            "model_path": "/models/gemma",
            "revision": _REV,
            "cache_dir": "/cache/gemma",
            "device": "cpu",
            "max_input_length": 512,
            "bind_host": "0.0.0.0",  # noqa: S104
        },
    },
}


def _memory() -> dict[str, object]:
    return TypeAdapter(dict[str, object]).validate_python(_RAW["memory"])


def _services() -> FleetServices:
    return parse_services(_RAW, _HOSTS)


def _target(tmp_path: Path, name: str = "air") -> FleetHostTarget:
    base: dict[str, str | None] = {
        "name": name,
        "ssh_target": None,
        "host_home": str(tmp_path / "host"),
        "python_bin": "/opt/py/bin/python3",
        "uv_bin": "/opt/uv/bin/uv",
        "node_bin": "/opt/node/bin/node",
        "pnpm_bin": "/opt/pnpm/bin/pnpm",
        "host_label": f"io.meiva.host.{name}",
        "web_label": f"io.meiva.web.{name}",
    }
    return FleetHostTarget(**base)  # pyright: ignore[reportArgumentType]


def _ops(target: FleetHostTarget, home: Path, *, present: bool = True) -> Ops:
    def runner(script: str, _stdin: bytes) -> tuple[int, bytes]:
        if "getpwuid" in script:
            return 0, str(home).encode()
        words = shlex.split(script)
        if words[:2] == ["ls", "-1"]:
            d = Path(words[2])
            return 0, "\n".join(sorted(p.name for p in d.iterdir()) if d.is_dir() else []).encode()
        if words[:1] == ["cat"] and len(words) == 2:
            p = Path(words[1])
            return (0, p.read_bytes()) if p.is_file() else (1, b"")
        if words[:2] == ["test", "-e"]:
            return (0 if present else 1), b""
        if words[:2] == ["launchctl", "print"]:
            return 1, b""
        raise AssertionError(f"unexpected shell call: {script}")

    return Ops(target, runner=runner)


def _legacy(agents: Path, kind: str, argv: list[str], cwd: str | None = None) -> None:
    agents.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "Label": f"io.meiva.metaharness.sidecar.{kind}",
        "ProgramArguments": argv,
        "EnvironmentVariables": {"GF_PATHS_DATA": "/data/grafana", "KEEP": "1"},
    }
    if cwd:
        payload["WorkingDirectory"] = cwd
    _ = (agents / f"io.meiva.metaharness.sidecar.{kind}.plist").write_bytes(plistlib.dumps(payload))


def test_parse_services_is_optional_and_closed() -> None:
    assert parse_services(None, _HOSTS) == FleetServices()
    for bad in (
        {"lgtm_host": "nowhere"},
        {"lgtm_host": "air", "extra": 1},
        {"memory": {**_memory(), "search_host": "ghost"}},
    ):
        with pytest.raises(ValueError, match=r"fleet host|Unknown keys"):
            _ = parse_services(bad, _HOSTS)


def test_remote_indexer_requires_search_address() -> None:
    memory = {**_memory(), "indexer_host": "studio"}
    with pytest.raises(ValueError, match="search_address"):
        _ = parse_services({"memory": memory}, _HOSTS)


def test_wanted_kinds_follow_placement() -> None:
    services = _services()
    assert wanted_kinds(services, "air") == (
        "otel-collector",
        "lgtm-loki",
        "lgtm-tempo",
        "lgtm-prometheus",
        "lgtm-grafana",
        "memory-search",
        "memory-indexer",
    )
    assert wanted_kinds(services, "mini") == ("otel-collector", "embeddinggemma")
    assert wanted_kinds(services, "studio") == ("otel-collector",)


def test_memory_args_point_indexer_at_remote_embedder() -> None:
    memory = _services().memory
    assert memory is not None
    indexer = memory_args("memory-indexer", Path("/h"), memory)
    assert "http://127.0.0.1:19531" in indexer
    assert any(
        a.startswith("http://mini.tailnet:") and a.endswith("/v1/embeddings") for a in indexer
    )
    assert _REV in memory_args("memory-search", Path("/h"), memory)
    with pytest.raises(ValueError, match="not a memory sidecar"):
        _ = memory_args("browser", Path("/h"), memory)


def test_lgtm_refusal_names_the_second_station() -> None:
    kinds = {"lgtm-grafana", "browser"}
    assert lgtm_refusal(_services(), "air", kinds) is None
    assert "services.lgtm_host is 'air'" in (lgtm_refusal(_services(), "mini", kinds) or "")
    assert "no services.lgtm_host" in (lgtm_refusal(FleetServices(), "mini", kinds) or "")
    assert lgtm_refusal(_services(), "mini", {"browser"}) is None


def test_unit_args_keep_binary_argv_without_wrapper() -> None:
    assert unit_args("lgtm-loki", ["/bin/loki", "-config.file=/c.yml"]) == [
        "/bin/loki",
        "-config.file=/c.yml",
    ]
    assert unit_args("browser", ["/py", "-m", "mod", "--a", "1"]) == ["--a", "1"]


def test_legacy_lgtm_is_retired_keeping_data_env_and_cwd(tmp_path: Path) -> None:
    agents = tmp_path / "Library" / "LaunchAgents"
    _legacy(agents, "lgtm-grafana", ["/opt/grafana", "server", "--homepath=/g"], "/g")
    target = _target(tmp_path)
    plan = plan_target(_ops(target, tmp_path), target, _services())
    grafana = next(c for c in plan.sidecars if c.kind == "lgtm-grafana")
    assert grafana.retire == ("io.meiva.metaharness.sidecar.lgtm-grafana.plist",)
    assert grafana.new_label == "io.meiva.host.air.sidecar.lgtm-grafana"
    assert list(grafana.daemon_args) == ["/opt/grafana", "server", "--homepath=/g"]
    new = _OBJ.validate_python(plistlib.loads(grafana.rendered))
    assert new["WorkingDirectory"] == "/g"
    env = TypeAdapter(dict[str, str]).validate_python(new["EnvironmentVariables"])
    assert env["GF_PATHS_DATA"] == "/data/grafana"
    assert env["KEEP"] == "1"
    assert grafana.blocked is None


def test_second_lgtm_station_blocks_apply_without_changes(tmp_path: Path) -> None:
    agents = tmp_path / "Library" / "LaunchAgents"
    _legacy(agents, "lgtm-loki", ["/opt/loki"])
    target = _target(tmp_path, "mini")
    plan = plan_target(_ops(target, tmp_path), target, _services())
    loki = next(c for c in plan.sidecars if c.kind == "lgtm-loki")
    assert loki.blocked is not None
    assert plan.report()["sidecars"] != []
    ops = _ops(target, tmp_path)
    with pytest.raises(RuntimeError, match="nothing was changed"):
        apply_target(
            ops,
            target,
            plan,
            sha="a" * 40,
            rid="rel-x",
            bundle=Path("/nonexistent.bundle"),
            detached_local=False,
        )


def test_missing_binaries_block_new_units(tmp_path: Path) -> None:
    target = _target(tmp_path, "studio")
    plan = plan_target(_ops(target, tmp_path, present=False), target, _services())
    collector = next(c for c in plan.sidecars if c.kind == "otel-collector")
    assert isinstance(collector, SidecarPlan)
    assert collector.blocked is not None
    assert collector.blocked.startswith("missing on the host")
    assert collector.new_label == "io.meiva.host.studio.sidecar.otel-collector"


def test_collector_is_added_on_every_host_and_is_idempotent(tmp_path: Path) -> None:
    target = _target(tmp_path, "studio")
    first = plan_target(_ops(target, tmp_path), target, _services())
    assert [c.kind for c in first.sidecars] == ["otel-collector"]
    agents = tmp_path / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    _ = (agents / "io.meiva.host.studio.sidecar.otel-collector.plist").write_bytes(
        first.sidecars[0].rendered
    )
    second = plan_target(_ops(target, tmp_path), target, _services())
    assert not second.sidecars[0].changed
    assert second.sidecars[0].rendered == first.sidecars[0].rendered


def test_binary_unit_plist_runs_through_binary_exec(tmp_path: Path) -> None:
    raw = render_sidecar_plist(
        host_home=tmp_path,
        user_home=tmp_path,
        entry_script=tmp_path / "bin" / "node_entry.py",
        python_bin=Path("/py"),
        node_name="air",
        kind="lgtm-loki",
        daemon_args=["/opt/loki"],
        extra_path="/usr/bin",
        extra_env={},
        working_directory=Path("/data/loki"),
    )
    plist = _OBJ.validate_python(plistlib.loads(raw))
    assert plist["WorkingDirectory"] == "/data/loki"
    argv = TypeAdapter(list[str]).validate_python(plist["ProgramArguments"])
    assert "services.entrypoints.binary_exec" in argv
    assert argv[-2:] == ["--", "/opt/loki"]
    assert "lgtm-loki" in BINARY_KINDS


def test_resolve_binary_requires_an_executable_absolute_path(tmp_path: Path) -> None:
    exe = tmp_path / "bin"
    _ = exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    assert resolve_binary([str(exe), "-x"]) == (str(exe), [str(exe), "-x"])
    plain = tmp_path / "plain"
    _ = plain.write_text("x", encoding="utf-8")
    plain.chmod(0o644)
    for bad in ([], ["relative/bin"], [str(tmp_path / "missing")], [str(plain)]):
        with pytest.raises(SystemExit):
            _ = resolve_binary(bad)


def test_without_a_services_block_the_plan_ignores_lgtm_and_collector(tmp_path: Path) -> None:
    agents = tmp_path / "Library" / "LaunchAgents"
    _legacy(agents, "lgtm-grafana", ["/opt/grafana", "server"], "/g")
    _legacy(agents, "otel-collector", ["/opt/otelcol"])
    _legacy(agents, "browser", ["/py", "-m", "mod", "--a", "1"])
    before = {p.name: p.read_bytes() for p in agents.iterdir()}
    target = _target(tmp_path, "mini")
    assert not FleetServices().enabled
    default = plan_target(_ops(target, tmp_path), target)
    explicit = plan_target(_ops(target, tmp_path), target, FleetServices())
    assert [c.kind for c in default.sidecars] == ["browser"]
    assert default.report() == explicit.report()
    assert all(
        "blocked" not in row
        for row in TypeAdapter(list[dict[str, object]]).validate_python(
            default.report()["sidecars"]
        )
    )
    assert all(c.blocked is None for c in default.sidecars)
    assert before == {p.name: p.read_bytes() for p in agents.iterdir()}


def test_a_services_block_enables_the_binary_units() -> None:
    assert _services().enabled


_UNIT_ENV = {
    "MEIVA_HOME": "/h",
    "MEIVA_MACHINE_NAME": "mini",
    "MEIVA_TELEMETRY_OTLP_ENDPOINT": "http://127.0.0.1:4319",
}


def test_a_desktop_mcp_unit_gets_its_launch_facts_as_flags() -> None:
    args = desktop_launch_args("computer-mcp", "mini", ["--home", "/h"], _UNIT_ENV)
    assert args == [
        "--home",
        "/h",
        "--machine-name",
        "mini",
        "--otlp-endpoint",
        "http://127.0.0.1:4319",
    ]
    assert desktop_launch_args("computer-mcp", "mini", args, _UNIT_ENV) == args


def test_a_browser_unit_takes_the_flags_only_for_its_in_unit_mcp() -> None:
    plain = ["--cdp-port", "9222"]
    assert desktop_launch_args("browser", "mini", plain, _UNIT_ENV) == plain
    args = desktop_launch_args("browser", "mini", ["--mcp-socket", "/s"], _UNIT_ENV)
    assert args[-4:] == ["--machine-name", "mini", "--otlp-endpoint", "http://127.0.0.1:4319"]


def test_other_units_are_left_as_they_are() -> None:
    assert desktop_launch_args("pty-sessions", "mini", ["--x"], _UNIT_ENV) == ["--x"]
