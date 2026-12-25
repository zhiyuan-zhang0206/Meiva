"""A start, a stop and an activation that fail or end at any of their steps.

A step is one file put in place or removed, one order to launchd or the request to end turns. Each
is made to fail, once or from then on, and to be the last thing meiva-root does. Whatever happened,
what the root says afterwards has to be true, and `meiva stop` with `meiva start` has to lead back to a
host that runs `host.json` on the active release.
"""

from __future__ import annotations

import json
import plistlib
import sys
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Literal, override

import pytest
from pydantic import TypeAdapter

from base.api_contracts.host.health import HostHealth
from base.api_contracts.host.root import (
    RootActivateReply,
    RootActivateRequest,
    RootLifecycleReply,
    RootLifecycleRequest,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessStatus,
    ServiceRef,
    ServiceState,
    UnitSpec,
)
from meiva_meta_harness.host_deploy import (
    HostLayout,
    HostUnits,
    SubprocessRunner,
    atomic_symlink,
    find_installed,
    parse_definition,
)
from meiva_meta_harness.host_deploy.tests.service_fixture import RunningServices
from meiva_meta_harness.host_deploy.tests.unit_fixture import units_of
from meiva_meta_harness.host_root.config import RootConfig, RootHost, load_root_config
from meiva_meta_harness.host_root.lifecycle import (
    RootEffects,
    activate_release,
    get_root_status,
    start_services,
    stop_services,
)

_UID = 501
_NOW = datetime(2026, 12, 24, tzinfo=UTC)
_STRANGER = "com.example.independent"
type _Fault = Literal["fails once", "fails from then on", "root ends before", "root ends after"]
type _Operation = Literal["start", "stop", "activate"]
_FAULTS: tuple[_Fault, ...] = (
    "fails once",
    "fails from then on",
    "root ends before",
    "root ends after",
)
_ARGUMENTS = TypeAdapter(dict[str, object])


class _RootEnded(BaseException):
    """The root's process is gone: nothing of it runs any more, no handler either."""


class _Steps:
    """Counts the steps of one operation and lets one of them go wrong."""

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.under: Path | None = None
        self.at = 0
        self.fault: _Fault | None = None
        self.end_next = False
        # What someone else does right after a step was ordered.
        self.after: dict[str, Callable[[], None]] = {}

    def arm(self, under: Path, at: int, fault: _Fault | None) -> None:
        self.seen, self.under, self.at, self.fault, self.end_next = [], under, at, fault, False

    def disarm(self) -> list[str]:
        self.under, self.fault, self.end_next, self.after = None, None, False, {}
        return self.seen

    def step(self, name: str) -> None:
        """Called right before the step takes place."""
        if self.end_next:
            raise _RootEnded
        self.seen.append(name)
        number = len(self.seen)
        if self.fault == "root ends before" and number == self.at:
            self.end_next = True
            raise _RootEnded
        if self.fault == "root ends after" and number == self.at:
            self.end_next = True
        if (self.fault == "fails once" and number == self.at) or (
            self.fault == "fails from then on" and number >= self.at
        ):
            raise OSError(f"injected at {name}")
        self.after.get(name, lambda: None)()

    def on_audit(self, event: str, args: tuple[object, ...]) -> None:
        if self.under is None or event not in {"os.rename", "os.remove"}:
            return
        path = Path(str(args[1 if event == "os.rename" else 0]))
        # What a write leaves behind under another name is not yet in its place.
        if path.is_relative_to(self.under) and "deploy-runs" not in path.parts:
            if event == "os.remove" and path.suffix != ".plist":
                return
            self.step(f"{event} {path.name}")


_STEPS = _Steps()
# An audit hook stays for the life of the process; this one does nothing while it is not armed.
sys.addaudithook(_STEPS.on_audit)


@pytest.fixture(autouse=True)
def _disarmed() -> Iterator[None]:
    yield
    _ = _STEPS.disarm()


class _Services(RunningServices):
    @override
    def stop(self, service: ServiceRef) -> None:
        if self.current(service).state is not ServiceState.NOT_LOADED:
            _STEPS.step(f"unload {service.label}")
        super().stop(service)

    @override
    def reload(self, unit: UnitSpec) -> int | None:
        self.stop(unit.service)
        # Puts the definition in place, which the audit hook sees, and then loads it.
        return super().reload(unit)

    @override
    def _start(self, service: ServiceRef, unit_path: Path | None) -> int:
        if service.label != _STRANGER:
            _STEPS.step(f"load {service.label}")
        return super()._start(service, unit_path)

    @override
    def post(
        self, url: str, body: Mapping[str, object], token: str | None, timeout: float
    ) -> tuple[int, dict[str, object]]:
        _STEPS.step("ask to end turns")
        return super().post(url, body, token, timeout)


class _Machine:
    def __init__(self, tmp_path: Path) -> None:
        self.top = tmp_path.resolve()
        self.home, self.user_home = self.top / "host", self.top / "user"
        self.agents = self.user_home / "Library" / "LaunchAgents"
        self.home.mkdir(parents=True)
        self.agents.mkdir(parents=True)
        token = self.home / "meiva.token"
        _ = token.write_text("fixture-root-token-0123456789\n")
        token.chmod(0o600)
        self.layout = HostLayout(self.home)
        for name, digit in (("rel-now", "a"), ("rel-new", "b")):
            self._release(name, digit * 40)
        atomic_symlink(self.layout.current_link, self.layout.releases_dir / "rel-now")
        atomic_symlink(self.harness_link, self.harness_link.parent / "releases" / ("a" * 40))
        self.write("now", 21281)
        self.supervisor = _Services(self.home)
        mono = [0.0]
        self.effects = RootEffects(
            supervisor=self.supervisor,
            uid=_UID,
            run_subprocess=self.supervisor.run,
            probe_health=self.supervisor.health,
            probe_url=self.supervisor.page,
            http_post=self.supervisor.post,
            clock=lambda: _NOW,
            monotonic=lambda: mono[0],
            sleep=lambda s: mono.__setitem__(0, mono[0] + s),
            render_units=self._render,
        )
        stranger = {"Label": _STRANGER, "ProgramArguments": ["/usr/bin/true"]}
        _ = (self.agents / f"{_STRANGER}.plist").write_bytes(plistlib.dumps(stranger))
        self.supervisor.set_running(ServiceRef(_STRANGER, _UID), 5000)
        self.restart_root()
        assert self.start().ok

    @property
    def harness_link(self) -> Path:
        return self.user_home / ".meiva" / "harness" / "current"

    def _release(self, name: str, commit: str) -> None:
        release = self.layout.releases_dir / name
        release.mkdir(parents=True)
        record = ReleaseRecord(commit, 1, "2026-12-24T00:00:00+00:00").to_json()
        _ = (release / RELEASE_RECORD).write_text(record)
        (self.harness_link.parent / "releases" / commit).mkdir(parents=True)

    def write(self, name: str, port: int) -> None:
        """Another `name` changes every label but those of the sidecars, and every port."""
        executables = dict.fromkeys(
            ("python_bin", "uv_bin", "node_bin", "pnpm_bin"), sys.executable
        )
        deploy: dict[str, object] = {
            **executables,
            "host_label": f"meiva.host.{name}",
            "web_label": f"meiva.web.{name}",
            "web_port": port + 9,
            "host": {"browser_session_db": str(self.home / "sessions.sqlite3")},
            "sidecars": {
                "computer-mcp": None,
                "mcp-daemon": None,
                "pty-sessions": {} if name == "now" else None,
            },
        }
        document: dict[str, object] = {
            "node": "mini",
            "cluster": "c",
            "port": port,
            "meiva_harness_executable": str(self.harness_link / "bin" / "meiva-harness"),
            "deploy": deploy,
        }
        self.save(document)

    def save(self, document: Mapping[str, object]) -> None:
        _ = (self.home / "host.json").write_text(json.dumps(document))

    def restart_root(self) -> None:
        read = partial(load_root_config, self.home, user_home=self.user_home)
        self.root = RootHost.of(read(), read)

    def _render(self, config: RootConfig, _release: Path, _run: SubprocessRunner) -> HostUnits:
        return units_of(config.deploy, home=self.home, user_home=self.user_home, agents=self.agents)

    def start(self) -> RootLifecycleReply:
        return start_services(self.root, RootLifecycleRequest(), effects=self.effects)

    def stop(self) -> RootLifecycleReply:
        return stop_services(self.root, RootLifecycleRequest(), effects=self.effects)

    def activate(self, *, force: bool = False) -> RootActivateReply:
        request = RootActivateRequest(release_id="rel-new", force=force)
        return activate_release(self.root, request, effects=self.effects)

    def do(self, operation: _Operation) -> RootLifecycleReply | RootActivateReply:
        operations: dict[_Operation, Callable[[], RootLifecycleReply | RootActivateReply]] = {
            "start": self.start,
            "stop": self.stop,
            "activate": self.activate,
        }
        return operations[operation]()

    def with_fault(
        self, operation: _Operation, at: int, fault: _Fault | None
    ) -> tuple[RootLifecycleReply | RootActivateReply | None, list[str]]:
        _STEPS.arm(self.top, at, fault)
        try:
            reply = self.do(operation)
        except _RootEnded:
            reply = None
        return reply, _STEPS.disarm()

    def status_is_true(self) -> None:
        """Healthy means that the Host of the active release runs and takes turns."""
        hosts = self.supervisor.hosts()
        current = self.layout.current_link.resolve()
        works = any(one.release == current and not one.quiescing for one in hosts)
        status = get_root_status(self.root, effects=self.effects, root_pid=1, root_sha=None)
        assert status.host_healthy == works
        assert {one.label for one in status.services if one.running} == {
            one.service.label for one in self.supervisor.alive().values()
        }

    def runs_what_it_should(self) -> None:
        current = self.layout.current_link.resolve()
        config = self.root.wanted()
        units = self._render(config, current, self.effects.run_subprocess)
        installed = find_installed(self.agents, self.home, uid=_UID)
        assert {one.service.label: one.definition for one in installed.services} == {
            one.label: one.definition() for one in units.units
        }
        alive = self.supervisor.alive().values()
        assert {one.service.label for one in alive} == {one.label for one in units.units}
        assert {one.release for one in alive} == {current}
        host = self.supervisor.host()
        assert host.ports[-1] == config.local_port and not host.quiescing
        assert self.harness_link.resolve().name == host.commit
        assert (self.layout.bin_dir / "node_entry.py").is_file()

    def stranger_is_untouched(self) -> None:
        assert self.supervisor.current(ServiceRef(_STRANGER, _UID)) == ProcessStatus(
            ServiceState.RUNNING, 5000
        )
        assert (self.agents / f"{_STRANGER}.plist").is_file()


def _prepared(tmp_path: Path, operation: _Operation) -> _Machine:
    """A host about to do `operation`, with a `host.json` that names other labels and ports."""
    machine = _Machine(tmp_path)
    if operation == "start":
        assert machine.stop().ok
    machine.write("renamed", 21381)
    return machine


def _steps_of(tmp_path: Path, operation: _Operation) -> list[str]:
    machine = _prepared(tmp_path, operation)
    reply, steps = machine.with_fault(operation, 0, None)
    assert reply is not None and reply.ok, reply
    if operation != "stop":
        machine.runs_what_it_should()
    return steps


def _reply_is_true(
    machine: _Machine,
    operation: _Operation,
    fault: _Fault,
    reply: RootLifecycleReply | RootActivateReply,
    where: str,
) -> None:
    if not reply.ok:
        assert reply.error, where
        return
    expected = [] if operation == "stop" else [machine.layout.current_link.resolve()]
    assert [one.release for one in machine.supervisor.hosts()] == expected, where
    assert reply.degraded or not fault.startswith("fails"), where
    if operation == "stop":
        return
    host, wanted = machine.supervisor.host(), machine.root.wanted()
    assert host.service.label == wanted.deploy.host_label, where
    assert host.ports[-1] == wanted.local_port, where
    if not reply.degraded:
        machine.runs_what_it_should()


def _start_leads_to_the_active_release(machine: _Machine, where: str) -> None:
    """At once, or after a stop that the refusal asks for."""

    def state() -> tuple[dict[str, bytes], set[str]]:
        files = {path.name: path.read_bytes() for path in machine.agents.iterdir()}
        return files, {one.service.label for one in machine.supervisor.alive().values()}

    before = state()
    started = machine.start()
    if not started.ok:
        assert started.error is not None, where
        assert started.error.endswith("Run `meiva stop`, then `meiva start`"), where
        assert state() == before, where
        assert machine.stop().ok and machine.supervisor.alive() == {}, where
        started = machine.start()
    assert started.ok and started.degraded == (), f"{where}; then {started}"
    machine.runs_what_it_should()


@pytest.mark.parametrize("fault", _FAULTS)
@pytest.mark.parametrize("operation", ["start", "stop", "activate"])
def test_after_a_fault_at_any_step_the_root_tells_the_truth_and_can_go_on(
    tmp_path: Path, operation: _Operation, fault: _Fault
) -> None:
    steps = _steps_of(tmp_path / "all", operation)
    assert len(steps) >= 4
    for at in range(1, len(steps) + 1):
        machine = _prepared(tmp_path / f"at-{at}", operation)
        reply, _ = machine.with_fault(operation, at, fault)
        where = f"{operation}, step {at} ({steps[at - 1]}) {fault}: {reply}"
        machine.stranger_is_untouched()
        machine.status_is_true()
        if reply is None:
            # launchd starts the root again.
            machine.restart_root()
            machine.status_is_true()
        else:
            _reply_is_true(machine, operation, fault, reply, where)
        _start_leads_to_the_active_release(machine, where)
        machine.stranger_is_untouched()


def test_a_host_that_does_not_stop_keeps_the_new_one_from_starting(tmp_path: Path) -> None:
    machine = _prepared(tmp_path, "activate")
    stop = machine.supervisor.stop

    class _Lingers(_Services):
        """The old Host does not end within the time it is given."""

        @override
        def stop(self, service: ServiceRef) -> None:
            if service.label == "meiva.host.now":
                raise TimeoutError(f"gui/501/{service.label} (pid=7) still runs after bootout")
            stop(service)

    lingering = _Lingers(machine.home)
    lingering.__dict__.update(machine.supervisor.__dict__)
    machine.effects = replace(machine.effects, supervisor=lingering)
    reply = machine.activate()
    assert not reply.ok and reply.error is not None
    assert "meiva.host.now (pid=7) still runs after bootout" in reply.error
    assert reply.error.endswith(
        "rel-now is active and its Host was asked to stop; run `meiva stop`, then `meiva start`"
    )
    assert reply.current_release == "rel-now" and reply.restarted_services == ()
    assert [one.service.label for one in machine.supervisor.hosts()] == ["meiva.host.now"]
    assert parse_definition((machine.agents / "meiva.host.now.plist").read_bytes())
    assert not (machine.agents / "meiva.host.renamed.plist").exists()


def test_an_edit_while_turns_end_is_found_before_a_service_is_stopped(tmp_path: Path) -> None:
    machine = _prepared(tmp_path, "activate")
    before = machine.supervisor.alive()
    # The step after the request to end turns would be the first to stop something.
    _STEPS.after = {"ask to end turns": partial(machine.write, "later", 21481)}
    reply = machine.activate()
    assert not reply.ok and reply.error == (
        f"{machine.home}/host.json was edited while this ran. rel-now is active and its Host was "
        "asked to stop; run `meiva stop`, then `meiva start`"
    )
    assert machine.supervisor.alive() == before and reply.restarted_services == ()
    machine.status_is_true()
    _start_leads_to_the_active_release(machine, "after the edit")


def test_an_edit_refuses_a_forced_activation_that_has_asked_nothing_of_the_host(
    tmp_path: Path,
) -> None:
    machine = _prepared(tmp_path, "activate")
    status = machine.supervisor.status

    class _EditedOnALook(_Services):
        @override
        def status(self, service: ServiceRef) -> ProcessStatus:
            if service.label == "meiva.host.now":
                machine.write("later", 21481)
            return status(service)

    looked_at = _EditedOnALook(machine.home)
    looked_at.__dict__.update(machine.supervisor.__dict__)
    machine.effects = replace(machine.effects, supervisor=looked_at)
    reply = machine.activate(force=True)
    assert not reply.ok and reply.error == (
        f"{machine.home}/host.json was edited while this ran. rel-now is active"
    )
    assert not machine.supervisor.host().quiescing


@pytest.mark.parametrize("put_back", [False, True])
@pytest.mark.parametrize("operation", ["start", "activate"])
def test_settings_that_only_the_host_has_read_are_not_reported_as_applied(
    tmp_path: Path, operation: _Operation, put_back: bool
) -> None:
    machine = _prepared(tmp_path, operation)
    probe = machine.effects.probe_health

    def probed(url: str, timeout: float) -> HostHealth | None:
        if put_back and "21481" in url:
            machine.write("renamed", 21381)
        return probe(url, timeout)

    machine.effects = replace(machine.effects, probe_health=probed)
    # The definition is in its place, and the Host reads `host.json` once it is loaded.
    _STEPS.after = {"load meiva.host.renamed": partial(machine.write, "later", 21481)}
    reply = machine.do(operation)
    assert machine.supervisor.host().ports[-1] == 21481
    assert not reply.ok and reply.error is not None
    assert "host.json was edited while this ran: the Host answers on port 21481" in reply.error
    assert "Run `meiva stop`, then `meiva start`" in reply.error
    _STEPS.after = {}
    _start_leads_to_the_active_release(machine, "after the edit")


@pytest.mark.parametrize("operation", ["start", "activate"])
def test_an_edit_that_keeps_the_port_is_found_once_the_host_answers(
    tmp_path: Path, operation: _Operation
) -> None:
    machine = _prepared(tmp_path, operation)
    _STEPS.after = {"load meiva.host.renamed": partial(machine.write, "later", 21381)}
    reply = machine.do(operation)
    assert not reply.ok and "host.json was edited while this ran" in (reply.error or "")
    _STEPS.after = {}
    _start_leads_to_the_active_release(machine, "after the edit")


@pytest.mark.parametrize("ours", [False, True])
def test_a_web_server_without_a_label_in_host_json_is_the_one_of_this_host(
    tmp_path: Path, ours: bool
) -> None:
    machine = _Machine(tmp_path)
    usual = "meiva.web.mini"
    document = object_of(json.loads, (machine.home / "host.json").read_text())
    assert is_object_dict(document) and is_object_dict(document["deploy"])
    if ours:
        document["deploy"]["web_label"] = usual
        machine.save(document)
        assert machine.stop().ok and machine.start().ok
    else:
        someone_elses = {"Label": usual, "ProgramArguments": ["/usr/bin/true"]}
        _ = (machine.agents / f"{usual}.plist").write_bytes(plistlib.dumps(someone_elses))
    before = (machine.agents / f"{usual}.plist").read_bytes()
    del document["deploy"]["web_label"]
    machine.save(document)
    assert machine.stop().ok
    reply = machine.start()
    assert reply.ok and reply.degraded == (), reply
    assert (usual in reply.stopped_or_started) is ours
    assert (machine.agents / f"{usual}.plist").read_bytes() == before
