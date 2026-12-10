"""services.supervision.meiva_root_glue.glue / .drill: the reference and drill assemblies."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import sys
import types
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from base.clock import Clock
from base.clock.tests.fakes import clock_at, clock_over
from base.clock.tests.manual_timers import ManualTimers
from base.cluster.dataplane.direct_url import ClusterDirectUrl
from base.config.tests.configuration import snapshot_process_config
from base.daemon.health import DaemonProbe
from base.host.system.tests.fake_commands import (
    DARWIN_ARM64,
    LINUX_X86,
    FakeCommands,
    Reply,
    fake_host,
)
from services.supervision.meiva_root.health import HealthMonitor
from services.supervision.meiva_root.manifest import (
    ROOT_ID,
    RestartPolicy,
    UnitManifest,
    UnitRegistry,
)
from services.supervision.meiva_root.probes import Probe, ProbeError
from services.supervision.meiva_root.supervisor import Supervisor
from services.supervision.meiva_root.wiring import WiringContext
from services.supervision.meiva_root_glue import drill, glue
from services.supervision.meiva_root_glue.diagnostic_probes import StationProbe
from services.supervision.meiva_root_glue.diagnostics import RootHealthRounds
from services.supervision.meiva_root_glue.tests.slices import probe_config, system_clock
from services.supervision.roster.composition import build_services
from services.supervision.roster.service_spec import GATEWAY, ServiceSpec

_SLEEPER = ["/bin/sleep", "60"]


def _spec(session: str, probe: Probe | None) -> ServiceSpec:
    return ServiceSpec(session, "true", GATEWAY, False, identity_probe=probe)


def _registry(unit_ids: tuple[str, ...]) -> UnitRegistry:
    manifests = [
        UnitManifest(
            id=unit_id,
            exec=tuple(_SLEEPER),
            restart=RestartPolicy.ALWAYS,
            attach=ROOT_ID,
        )
        for unit_id in unit_ids
    ]
    return UnitRegistry(manifests)


def _context(
    tmp_path: Path, registry: UnitRegistry, *, clock: Clock | None = None
) -> WiringContext:
    log_dir = tmp_path / "logs"
    clock = system_clock() if clock is None else clock
    return WiringContext(
        supervisor=Supervisor(
            registry,
            environ=dict(os.environ),
            run_dir=tmp_path,
            clock=clock,
            root_pid=os.getpid(),
        ),
        registry=registry,
        run_dir=tmp_path,
        log_dir=log_dir,
        clock=clock,
    )


async def test_reference_wiring_registers_gated_specs(tmp_path: Path) -> None:
    registry = _registry(("svc-a",))
    context = _context(tmp_path, registry)
    specs = (
        _spec("svc-a", lambda: DaemonProbe.up("fine")),
        _spec("svc-b", lambda: DaemonProbe.up("not monitored")),
        _spec("svc-c", None),
    )
    participants = glue.build_wiring(
        context, config=snapshot_process_config(), diagnostics=(), services=specs
    )
    await context.supervisor.start()
    try:
        assert len(participants) == 1
        monitor = participants[0]
        assert isinstance(monitor, RootHealthRounds)
        await monitor.run_round()
        health = cast("dict[str, dict[str, object]]", monitor.health_snapshot())
        # Only svc-a is requested by this exact root manifest.
        assert set(health) == {"svc-a", "observer:root-health"}
        assert health["observer:root-health"]["expected_since"] is None
        assert isinstance(health["observer:root-health"]["last_completed_at"], float)
        assert health["svc-a"]["last_verdict"] == "alive"
        status = await context.supervisor.status()
        assert "health" in status
    finally:
        await context.supervisor.shutdown()


async def test_static_probe_seam_resolves_lazily(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = _registry(("svc-host",))
    context = _context(tmp_path, registry)
    module = types.ModuleType("wiring_fixture_probe")
    setattr(module, "probe", lambda: DaemonProbe.up("static"))  # noqa: B010 - dynamic module attr
    monkeypatch.setitem(sys.modules, "wiring_fixture_probe", module)
    participants = glue.build_wiring(
        context,
        config=snapshot_process_config(),
        diagnostics=(),
        services=(),
        static_probes={"svc-host": "wiring_fixture_probe:probe"},
    )
    await context.supervisor.start()
    try:
        monitor = participants[0]
        assert isinstance(monitor, RootHealthRounds)
        await monitor.run_round()
        health = cast("dict[str, dict[str, object]]", monitor.health_snapshot())
        assert health["svc-host"]["last_verdict"] == "alive"
    finally:
        await context.supervisor.shutdown()


async def test_unresolvable_static_probe_yields_no_verdict(tmp_path: Path) -> None:
    registry = _registry(("svc-host",))
    context = _context(tmp_path, registry)
    participants = glue.build_wiring(
        context,
        config=snapshot_process_config(),
        diagnostics=(),
        services=(),
        static_probes={"svc-host": "no_such_probe_module:probe"},
    )
    await context.supervisor.start()
    try:
        monitor = participants[0]
        assert isinstance(monitor, RootHealthRounds)
        await monitor.run_round()  # no crash; no verdict, no action
        health = cast("dict[str, dict[str, object]]", monitor.health_snapshot())
        assert health["svc-host"]["last_verdict"] == "unavailable"
    finally:
        await context.supervisor.shutdown()


async def test_drill_wiring_verifies_claims(tmp_path: Path) -> None:
    registry = _registry(("light-a", "light-b"))
    context = _context(tmp_path, registry)
    await context.supervisor.start()
    try:
        participants = drill.build_drill_wiring(context)
        assert len(participants) == 1
        monitor = participants[0]
        assert isinstance(monitor, HealthMonitor)
        await monitor.run_round()
        health = cast("dict[str, dict[str, object]]", monitor.health_snapshot())
        assert health["light-a"]["last_verdict"] == "alive"
        assert health["light-b"]["last_verdict"] == "alive"
        # An operator stop is expected state: reported, never counted.
        await context.supervisor.down("light-b")
        await monitor.run_round()
        health = cast("dict[str, dict[str, object]]", monitor.health_snapshot())
        assert health["light-b"]["last_verdict"] == "down"
        assert health["light-b"]["restart_attempts"] == 0
    finally:
        await context.supervisor.shutdown()


class _TreeStub:
    def __init__(
        self, view: dict[str, object] | None = None, error: Exception | None = None
    ) -> None:
        self._view = view
        self._error = error

    def tree_view(self) -> dict[str, object]:
        if self._error is not None:
            raise self._error
        assert self._view is not None
        return self._view


def _view(*units: dict[str, object]) -> dict[str, object]:
    return {"root_pid": 1, "units": list(units)}


def test_drill_liveness_probe_reads_the_raw_tree() -> None:
    dead = drill.liveness_probe(
        _TreeStub(_view({"id": "u1", "state": "running", "pid": 999_999_999})),
        "u1",
        clock=system_clock(),
    )
    assert dead().verdict.value == "down"  # claimed running, pid not alive

    live = drill.liveness_probe(
        _TreeStub(_view({"id": "u1", "state": "running", "pid": os.getpid()})),
        "u1",
        clock=system_clock(),
    )
    assert live().verdict.value == "alive"

    stopped = drill.liveness_probe(
        _TreeStub(_view({"id": "u1", "state": "stopped", "pid": None})), "u1", clock=system_clock()
    )
    assert stopped().verdict.value == "down"

    missing = drill.liveness_probe(_TreeStub(_view()), "u1", clock=system_clock())
    assert missing().verdict.value == "down"

    broken = drill.liveness_probe(
        _TreeStub(error=RuntimeError("no tree")), "u1", clock=system_clock()
    )
    assert broken().verdict.value == "unavailable"


def test_drill_heartbeat_probe_requires_freshness(tmp_path: Path) -> None:
    heartbeat_dir = tmp_path / "heartbeat"
    heartbeat_dir.mkdir()
    beat = heartbeat_dir / "u1.beat"
    beat.touch()
    instant = datetime(2026, 8, 1, 12, tzinfo=UTC)
    stamp = instant.timestamp()
    os.utime(beat, (stamp, stamp))
    probe = drill.liveness_probe(
        _TreeStub(_view({"id": "u1", "state": "running", "pid": os.getpid()})),
        "u1",
        heartbeat_dir=heartbeat_dir,
        clock=clock_at(instant),
    )

    fresh = probe()
    assert fresh.verdict.value == "alive"
    assert "heartbeat" in fresh.detail

    stale_at = stamp - 30.0
    os.utime(beat, (stale_at, stale_at))
    stale = probe()
    assert stale.verdict.value == "down"
    assert "stale" in stale.detail

    beat.unlink()
    assert probe().verdict.value == "alive"  # no heartbeat published -> liveness only


def test_reference_wiring_refuses_unobserved_manifest_unit(tmp_path: Path) -> None:
    context = _context(tmp_path, _registry(("svc-a",)))
    with pytest.raises(ProbeError, match="lack readiness probes: svc-a"):
        glue.build_wiring(
            context,
            config=snapshot_process_config(),
            diagnostics=(),
            services=(),
        )


async def test_glue_uses_service_grace_and_shared_readiness_tiers(
    tmp_path: Path,
) -> None:
    from base.deploy.progress_timeout import (
        NON_CRITICAL_SERVICE_READY_TIMEOUT_S,
        SERVICE_READY_TIMEOUT_S,
    )

    timers = ManualTimers()
    names = ("gate", "labeler", "loki")
    context = _context(tmp_path, _registry(names), clock=clock_over(timers))
    loki_ready = False

    def probe_loki() -> DaemonProbe:
        if loki_ready:
            return DaemonProbe.up("ingester ready")
        return DaemonProbe.down("ingester replaying WAL")

    loki = next(spec for spec in build_services(home=tmp_path) if spec.session == "loki")
    specs = (
        _spec("gate", lambda: DaemonProbe.down("starting")),
        _spec("labeler", lambda: DaemonProbe.down("starting")),
        replace(loki, identity_probe=probe_loki),
    )
    rounds = glue.build_wiring(
        context, config=snapshot_process_config(), diagnostics=(), services=specs
    )[0]
    await context.supervisor.start()
    try:
        assert isinstance(rounds, RootHealthRounds)
        await rounds.run_round()
        health = cast("dict[str, dict[str, object]]", rounds.health_snapshot())
        for name, budget in (
            ("gate", SERVICE_READY_TIMEOUT_S),
            ("labeler", NON_CRITICAL_SERVICE_READY_TIMEOUT_S),
            ("loki", 180.0),
        ):
            assert health[name]["startup_remaining_s"] == budget
            assert health[name]["last_verdict"] == "down"
            assert health[name]["restart_attempts"] == 0

        generation = context.supervisor.health_generation("loki")
        assert generation is not None
        timers.advance(61)
        await rounds.run_round()
        health = cast("dict[str, dict[str, object]]", rounds.health_snapshot())
        assert health["loki"]["restart_attempts"] == 0
        assert context.supervisor.health_generation("loki") == generation

        timers.advance(61)
        loki_ready = True
        await rounds.run_round()
        health = cast("dict[str, dict[str, object]]", rounds.health_snapshot())
        assert health["loki"]["last_verdict"] == "alive"
        assert health["loki"]["startup_remaining_s"] == 0
        assert context.supervisor.health_generation("loki") == generation
    finally:
        await context.supervisor.shutdown()


def test_launched_services_reads_the_root_manifest(tmp_path: Path) -> None:
    from services.supervision.meiva_root_glue.manifests import launched_services

    path = tmp_path / "manifests.json"
    # meiva:note
    # nothing was ever launched
    assert launched_services(path) is None
    units = [{"id": name, "exec": ["true"], "restart": "never"} for name in ("gateway", "frontend")]
    path.write_text(json.dumps({"units": units}), encoding="utf-8")
    assert launched_services(path) == frozenset({"gateway", "frontend"})


def test_static_probe_references_are_read_only() -> None:
    import operator

    with pytest.raises(TypeError):
        operator.setitem(cast(Any, glue.STATIC_PROBES), "svc-host", "wiring_fixture_probe:probe")


async def test_reference_station_and_writer_share_one_entry_gate(
    tmp_path: Path,
) -> None:
    boot = snapshot_process_config()
    boot.set_field("machine_serve_gateway", True)
    rounds = glue.build_wiring(
        _context(tmp_path, _registry(())),
        config=boot,
        probe_config=probe_config(
            db_url="postgresql://remote.invalid/meiva",
            redis_url="redis://remote.invalid:6379/0",
            observability_url="http://station.invalid",
            observability_otlp_port=4325,
        ),
        services=(),
    )[0]
    assert isinstance(rounds, RootHealthRounds)
    station_check = next(
        check for check in rounds._diagnostics._checks if check.name == "observatory-station"
    )
    station = cast("StationProbe", getattr(station_check.probe, "__self__", None))
    assert station is not None
    writer_db = rounds._clients.database()
    station_db = station._database()
    assert writer_db._gate is station_db._gate
    assert isinstance(writer_db._direct_url, ClusterDirectUrl)
    assert isinstance(station_db._direct_url, ClusterDirectUrl)
    assert writer_db._direct_url.local_host == rounds._machine.host
    assert station_db._direct_url.local_host == rounds._machine.host
    await rounds.stop()


# meiva:note
# The agent-host memory budget is opt-in and platform-gated. A cap that does nothing is
# worse than no cap: it lets an operator believe the plane is bounded. These tests pin
# the three ways it declines (zero, non-Linux, no usable systemd) and the one way it
# applies, through explicit parameters rather than patched module state.
# meiva:note
# The runtime dir is what makes `systemd-run --user` reachable at all. Pinning it separately
# from the caps decision keeps the two failures apart: "this systemd cannot scope" and "this
# process never knew where the user bus was" look identical from cgroup memory.max, and only
# the second one is repairable at assembly time.
def test_user_runtime_dir_prefers_the_configured_value() -> None:
    assert (
        glue.user_runtime_dir(
            {"XDG_RUNTIME_DIR": "/run/user/7"}, uid=1000, isdir=lambda _path: True
        )
        == "/run/user/7"
    )


def test_user_runtime_dir_defaults_to_the_uid_path_when_it_exists() -> None:
    assert (
        glue.user_runtime_dir({}, uid=1000, isdir=lambda path: path == "/run/user/1000")
        == "/run/user/1000"
    )


def test_user_runtime_dir_refuses_to_invent_an_absent_path() -> None:
    assert glue.user_runtime_dir({}, uid=1000, isdir=lambda _path: False) is None


def test_ensure_user_runtime_dir_puts_it_where_children_inherit_it() -> None:
    environ: dict[str, str] = {}
    resolved = glue.ensure_user_runtime_dir(
        environ, uid=1000, isdir=lambda path: path == "/run/user/1000"
    )
    assert resolved == "/run/user/1000"
    assert environ["XDG_RUNTIME_DIR"] == "/run/user/1000"


def test_ensure_user_runtime_dir_leaves_an_existing_value_alone() -> None:
    environ = {"XDG_RUNTIME_DIR": "/run/user/1000"}
    assert (
        glue.ensure_user_runtime_dir(environ, uid=1000, isdir=lambda _path: False)
        == "/run/user/1000"
    )
    assert environ["XDG_RUNTIME_DIR"] == "/run/user/1000"


# meiva:note
# The complaint about a missing runtime dir is conditional on someone wanting a cap on a
# platform that has one. Without the guard a healthy macOS machine logs an error naming a
# Linux mechanism on every assembly, which is how a real alert gets trained into noise.
def test_memory_cap_wanted_only_on_linux_with_a_budget() -> None:
    agent = glue.UnitBudget(unit_id="agent-host", max_mb=18432, swap_max_mb=0)
    exec_host = glue.UnitBudget(unit_id="exec-host", max_mb=0, swap_max_mb=0)
    assert glue.memory_cap_wanted(budgets=[agent], platform="linux") is True
    assert glue.memory_cap_wanted(budgets=[agent], platform="darwin") is False
    assert glue.memory_cap_wanted(budgets=[exec_host], platform="linux") is False


def test_unit_caps_are_off_by_default() -> None:
    budget = glue.UnitBudget(unit_id="exec-host", max_mb=0, swap_max_mb=0)
    assert glue.unit_memory_caps(budgets=[budget], platform="linux", scope_available=True) == {}


def test_unit_caps_decline_where_cgroups_do_not_exist() -> None:
    budget = glue.UnitBudget(unit_id="exec-host", max_mb=18944, swap_max_mb=0)
    assert glue.unit_memory_caps(budgets=[budget], platform="darwin", scope_available=True) == {}


def test_unit_caps_decline_when_systemd_cannot_scope() -> None:
    budget = glue.UnitBudget(unit_id="exec-host", max_mb=18944, swap_max_mb=0)
    assert glue.unit_memory_caps(budgets=[budget], platform="linux", scope_available=False) == {}


def test_each_capped_unit_keeps_its_own_budget() -> None:
    budgets = [
        glue.UnitBudget(unit_id="agent-host", max_mb=18432, swap_max_mb=0),
        glue.UnitBudget(unit_id="exec-host", max_mb=18944, swap_max_mb=0),
    ]
    caps = glue.unit_memory_caps(budgets=budgets, platform="linux", scope_available=True)
    assert caps == {
        "agent-host": glue.UnitMemoryCap(max_mb=18432, swap_max_mb=0),
        "exec-host": glue.UnitMemoryCap(max_mb=18944, swap_max_mb=0),
    }


def test_an_uncapped_unit_is_left_alone_and_does_not_need_the_probe() -> None:
    budgets = [
        glue.UnitBudget(unit_id="agent-host", max_mb=0, swap_max_mb=0),
        glue.UnitBudget(unit_id="exec-host", max_mb=18944, swap_max_mb=0),
    ]
    caps = glue.unit_memory_caps(budgets=budgets, platform="linux", scope_available=True)
    assert caps == {"exec-host": glue.UnitMemoryCap(max_mb=18944, swap_max_mb=0)}


def test_the_launch_rewrite_wraps_only_the_capped_units() -> None:
    caps = {
        "agent-host": glue.UnitMemoryCap(max_mb=18432, swap_max_mb=0),
        "exec-host": glue.UnitMemoryCap(max_mb=18944, swap_max_mb=0),
    }
    argv = ["python", "-m", "services.agent_runner.agent_host"]
    assert glue.memory_scoped_argv("agent-host", argv, caps=caps) == [
        "systemd-run",
        "--user",
        "--scope",
        "--collect",
        "-p",
        "MemoryMax=18432M",
        "-p",
        "MemorySwapMax=0M",
        "-p",
        "OOMPolicy=continue",
        "--",
        *argv,
    ]
    exec_argv = ["python", "-m", "services.agent_runner.exec_host.daemon"]
    assert glue.memory_scoped_argv("exec-host", exec_argv, caps=caps) == [
        "systemd-run",
        "--user",
        "--scope",
        "--collect",
        "-p",
        "MemoryMax=18944M",
        "-p",
        "MemorySwapMax=0M",
        "-p",
        "OOMPolicy=continue",
        "--",
        *exec_argv,
    ]
    assert glue.memory_scoped_argv("gateway", argv, caps=caps) == argv


# meiva:note
# The root loads this factory from the string reference in its launch plan
# (`services.supervision.meiva_root_glue.glue:build_wiring`) and calls it with the wiring context
# alone, so the signature must accept exactly that call.
def test_the_launch_plans_reference_calls_the_factory_with_the_context_alone() -> None:
    inspect.signature(glue.build_wiring).bind(object())


def test_can_scope_units_passes_explicit_env_and_largest_budgets_to_runner() -> None:
    budgets = [
        glue.UnitBudget(unit_id="agent-host", max_mb=18432, swap_max_mb=0),
        glue.UnitBudget(unit_id="exec-host", max_mb=18944, swap_max_mb=256),
    ]
    commands = FakeCommands()
    commands.on("systemd-run", Reply(returncode=0), Reply(returncode=1), OSError("missing"))
    probe_env = {"PATH": "/usr/bin", "XDG_RUNTIME_DIR": "/run/user/1000"}

    assert (
        glue.can_scope_units(budgets=budgets, platform="darwin", env=probe_env, run=commands)
        is False
    )
    assert (
        glue.can_scope_units(
            budgets=[glue.UnitBudget(unit_id="agent-host", max_mb=0)],
            platform="linux",
            env=probe_env,
            run=commands,
        )
        is False
    )
    assert commands.calls == []

    assert (
        glue.can_scope_units(budgets=budgets, platform="linux", env=probe_env, run=commands) is True
    )
    assert commands.calls[0].argv == (
        "systemd-run",
        "--user",
        "--scope",
        "--collect",
        "-p",
        "MemoryMax=18944M",
        "-p",
        "MemorySwapMax=256M",
        "-p",
        "OOMPolicy=continue",
        "true",
    )
    assert commands.calls[0].kwargs["env"] == probe_env

    assert (
        glue.can_scope_units(budgets=budgets, platform="linux", env=probe_env, run=commands)
        is False
    )
    assert (
        glue.can_scope_units(budgets=budgets, platform="linux", env=probe_env, run=commands)
        is False
    )


def _recording_systemd_launcher() -> tuple[Any, dict[str, tuple[tuple[str, ...], dict[str, str]]]]:
    spawned: dict[str, tuple[tuple[str, ...], dict[str, str]]] = {}

    async def launcher(*argv: str, **options: Any) -> asyncio.subprocess.Process:
        env = dict(cast("dict[str, str]", options["env"]))
        if argv[0] == "systemd-run":
            inner = argv[argv.index("--") + 1 :]
            spawned["agent-host"] = (argv, env)
            return await asyncio.create_subprocess_exec(*inner, **options)
        spawned["gateway"] = (argv, env)
        return await asyncio.create_subprocess_exec(*argv, **options)

    return launcher, spawned


# meiva:note
# Regression for the 2026-11-03 Linux cold-start failure: when `Supervisor` starts without
# `XDG_RUNTIME_DIR` in its initial `environ` while `/run/user/<uid>` exists, `bind_memory_budget`
# repairs `XDG_RUNTIME_DIR` on `supervisor`'s launch environment so BOTH the `systemd-run --user`
# scope probe AND `Supervisor._spawn` receive `XDG_RUNTIME_DIR=/run/user/<uid>`, without mutating
# global `os.environ`, while per-unit `manifest.env` overrides still take precedence.
async def test_bind_memory_budget_repairs_launch_env_for_both_scope_probe_and_spawn(
    tmp_path: Path,
) -> None:
    runtime_root = tmp_path / "run_user"
    expected_runtime_dir = runtime_root / "1000"
    expected_runtime_dir.mkdir(parents=True)

    agent_plain = tuple(_SLEEPER)
    gateway_plain = ("/bin/sleep", "61")
    registry = UnitRegistry(
        [
            UnitManifest("agent-host", agent_plain, RestartPolicy.ALWAYS, ROOT_ID),
            UnitManifest(
                "gateway",
                gateway_plain,
                RestartPolicy.ALWAYS,
                ROOT_ID,
                (("XDG_RUNTIME_DIR", "/gateway/override"),),
            ),
        ]
    )

    launcher, spawned = _recording_systemd_launcher()
    original_global_xdg = os.environ.get("XDG_RUNTIME_DIR")
    initial_env = {k: v for k, v in os.environ.items() if k != "XDG_RUNTIME_DIR"}
    supervisor = Supervisor(
        registry,
        environ=initial_env,
        run_dir=tmp_path / "run",
        clock=system_clock(),
        root_pid=os.getpid(),
        spawn=launcher,
    )
    commands = FakeCommands()
    commands.on("systemd-run", Reply(returncode=0))
    host = fake_host(commands, platform=LINUX_X86, uid=1000, environ={})

    glue.bind_memory_budget(
        supervisor,
        host=host,
        budgets=[glue.UnitBudget(unit_id="agent-host", max_mb=18432, swap_max_mb=0)],
        retire_after_failures=3,
        runtime_root=runtime_root,
    )

    assert os.environ.get("XDG_RUNTIME_DIR") == original_global_xdg
    assert commands.calls[0].kwargs["env"]["XDG_RUNTIME_DIR"] == str(expected_runtime_dir)

    await supervisor.start()
    try:
        assert spawned["agent-host"][0] == (
            "systemd-run",
            "--user",
            "--scope",
            "--collect",
            "-p",
            "MemoryMax=18432M",
            "-p",
            "MemorySwapMax=0M",
            "-p",
            "OOMPolicy=continue",
            "--",
            *agent_plain,
        )
        assert spawned["agent-host"][1]["XDG_RUNTIME_DIR"] == str(expected_runtime_dir)
        assert spawned["gateway"] == (
            gateway_plain,
            {**initial_env, "XDG_RUNTIME_DIR": "/gateway/override"},
        )
        units = {
            cast(str, row["id"]): (row["state"], row["launch_rewrite"])
            for row in cast("list[dict[str, object]]", (await supervisor.status())["units"])
        }
        assert units == {"agent-host": ("running", "on"), "gateway": ("running", "on")}
    finally:
        await supervisor.shutdown()


async def test_bind_memory_budget_probes_without_xdg_when_runtime_dir_is_absent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    initial_env = {k: v for k, v in os.environ.items() if k != "XDG_RUNTIME_DIR"}
    supervisor = Supervisor(
        _registry(("agent-host",)),
        environ=initial_env,
        run_dir=tmp_path / "run",
        clock=system_clock(),
        root_pid=os.getpid(),
    )
    commands = FakeCommands()
    commands.on("systemd-run", Reply(returncode=1))
    host = fake_host(commands, platform=LINUX_X86, uid=1000, environ={})
    caplog.set_level(logging.ERROR, logger="services.supervision.meiva_root_glue.glue")

    glue.bind_memory_budget(
        supervisor,
        host=host,
        budgets=[glue.UnitBudget(unit_id="agent-host", max_mb=18432, swap_max_mb=0)],
        retire_after_failures=3,
        runtime_root=tmp_path / "absent_run_user",
    )

    assert "no user runtime dir" in caplog.text
    assert len(commands.calls) == 1
    assert "XDG_RUNTIME_DIR" not in commands.calls[0].kwargs["env"]
    assert "XDG_RUNTIME_DIR" not in supervisor.launch_environ()

    caplog.clear()
    mac_commands = FakeCommands()
    glue.bind_memory_budget(
        supervisor,
        host=fake_host(mac_commands, platform=DARWIN_ARM64, uid=501, environ={}),
        budgets=[glue.UnitBudget(unit_id="agent-host", max_mb=18432, swap_max_mb=0)],
        retire_after_failures=3,
        runtime_root=tmp_path / "absent_run_user",
    )
    assert caplog.text == ""
    assert mac_commands.calls == []
