"""A start and an activation run what the release makes of `host.json` at that moment.

`host.json`, the release's `host preflight` and the unit files are real; launchd and the processes it
runs are not (`service_fixture`).
"""

import json
import plistlib
import shlex
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.api_contracts.host.root import (
    RootActivateReply,
    RootActivateRequest,
    RootLifecycleRequest,
    RootStatusReply,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessStatus,
    ServiceRef,
    ServiceState,
)
from meiva_meta_harness.host_deploy import (
    HostLayout,
    HostUnits,
    RenderedUnit,
    SubprocessRunner,
    atomic_symlink,
    default_run_subprocess,
    sidecar_plist_label,
)
from meiva_meta_harness.host_deploy.tests.service_fixture import RunningServices
from meiva_meta_harness.host_root.config import RootConfig, RootHost, load_root_config
from meiva_meta_harness.host_root.lifecycle import (
    RootEffects,
    activate_release,
    get_root_status,
    start_services,
    stop_services,
)

_UID = 501
_HOST, _WEB = "meiva.host.mini", "meiva.web.mini"
_BROWSER = sidecar_plist_label("mini", "browser")
_SHA, _NEW_SHA = "a" * 40, "b" * 40
_ARGS = TypeAdapter(dict[str, object])


class _Machine:
    """A host on which every service runs what `host.json` said at first."""

    def __init__(self, tmp_path: Path) -> None:
        self.home, self.user_home = (tmp_path / "host").resolve(), (tmp_path / "user").resolve()
        self.home.mkdir()
        self.agents = self.user_home / "Library" / "LaunchAgents"
        self.agents.mkdir(parents=True)
        token = self.home / "meiva.token"
        _ = token.write_text("fixture-root-token-0123456789\n")
        token.chmod(0o600)
        self.layout = HostLayout(self.home)
        self.deploy: dict[str, object] = {
            "python_bin": sys.executable,
            "uv_bin": sys.executable,
            "node_bin": sys.executable,
            "pnpm_bin": sys.executable,
            "host_label": _HOST,
            "web_label": _WEB,
            "web_port": 21290,
            "host": {"browser_session_db": str(self.home / "sessions.sqlite3")},
            "sidecars": {"computer-mcp": None, "mcp-daemon": None, "pty-sessions": None},
        }
        self.port = 21281
        self.credentials: str | None = None
        self.write()
        release = self.release("rel-now", sha=_SHA)
        (release / ".venv").symlink_to(sys.prefix)
        atomic_symlink(self.layout.current_link, release)
        self.restart_root()
        self.supervisor = RunningServices(self.home, other_commands=default_run_subprocess)
        self.quiesced = self.supervisor.quiesced
        self.probed = self.supervisor.probed
        mono = [0.0]
        self.effects = RootEffects(
            supervisor=self.supervisor,
            uid=_UID,
            run_subprocess=self.supervisor.run,
            probe_health=self.supervisor.health,
            probe_url=self.supervisor.page,
            http_post=self.supervisor.post,
            clock=lambda: datetime(2026, 12, 24, tzinfo=UTC),
            monotonic=lambda: mono[0],
            sleep=lambda s: mono.__setitem__(0, mono[0] + s),
        )
        assert self.start() == ()
        self.supervisor.calls.clear()
        self.probed.clear()

    def restart_root(self) -> None:
        """A new meiva-root process, which reads `host.json` as it is now."""
        read = partial(load_root_config, self.home, user_home=self.user_home)
        self.root = RootHost.of(read(), read)

    def write(self, **deploy: object) -> None:
        self.deploy.update(deploy)
        document = {
            "node": "mini",
            "cluster": "c",
            "port": self.port,
            "credentials_file": self.credentials,
            "deploy": self.deploy,
        }
        _ = (self.home / "host.json").write_text(json.dumps(document))

    def release(self, name: str, *, sha: str = _NEW_SHA) -> Path:
        release = self.layout.releases_dir / name
        release.mkdir(parents=True)
        record = ReleaseRecord(sha, 1, "2026-12-24T00:00:00+00:00").to_json()
        _ = (release / RELEASE_RECORD).write_text(record)
        return release

    def state(self, label: str) -> ServiceState:
        return self.supervisor.current(ServiceRef(label, _UID)).state

    def plist(self, label: str) -> Path:
        return self.agents / f"{label}.plist"

    def arguments(self, label: str) -> str:
        return str(_ARGS.validate_python(plistlib.loads(self.plist(label).read_bytes())))

    def installed(self) -> dict[str, bytes]:
        return {path.stem: path.read_bytes() for path in self.agents.iterdir()}

    def start(self) -> tuple[str, ...]:
        reply = start_services(self.root, RootLifecycleRequest(), effects=self.effects)
        assert reply.ok, reply.error
        return reply.degraded

    def refused_start(self) -> str:
        reply = start_services(self.root, RootLifecycleRequest(), effects=self.effects)
        assert not reply.ok and reply.error is not None and reply.stopped_or_started == ()
        return reply.error

    def activate(self, release_id: str) -> RootActivateReply:
        return activate_release(
            self.root, RootActivateRequest(release_id=release_id), effects=self.effects
        )

    def status(self) -> RootStatusReply:
        return get_root_status(self.root, effects=self.effects, root_pid=1, root_sha=None)

    def stop(self) -> None:
        reply = stop_services(self.root, RootLifecycleRequest(), effects=self.effects)
        assert reply.ok, reply.error


@pytest.fixture
def machine(tmp_path: Path) -> _Machine:
    return _Machine(tmp_path)


def test_a_stop_and_a_start_apply_host_json(machine: _Machine) -> None:
    before = machine.arguments(_WEB)
    launcher = machine.layout.bin_dir / "node_entry.py"
    shipped = launcher.read_text()
    _ = launcher.write_text("# of another release\n")
    machine.port = 21381
    machine.write(web_port=21390, env={"HTTPS_PROXY": "http://proxy.invalid:8080"})

    machine.stop()
    # The stop still talks to the Host where it runs.
    assert machine.quiesced == ["http://127.0.0.1:21281/host-local/quiesce"]
    assert machine.start() == ()

    assert "21390" not in before and "21390" in machine.arguments(_WEB)
    assert "http://localhost:21390" in machine.arguments(_HOST)
    assert "http://proxy.invalid:8080" in machine.arguments(_BROWSER)
    # launchd runs the file only once the job is loaded from it again.
    reloaded = [call.service.label for call in machine.supervisor.calls if call.action == "reload"]
    assert reloaded == [_HOST, _BROWSER, _WEB]
    assert "http://127.0.0.1:21381/healthz" in machine.probed
    assert "http://127.0.0.1:21390/login" in machine.probed
    assert launcher.read_text() == shipped

    machine.stop()
    assert machine.quiesced[1:] == ["http://127.0.0.1:21381/host-local/quiesce"]


def _broken_json(machine: _Machine) -> None:
    _ = (machine.home / "host.json").write_text('{"node": "mini",')


def _unknown_field(machine: _Machine) -> None:
    machine.write(web_prot=21390)


def _missing_interpreter(machine: _Machine) -> None:
    machine.write(python_bin=str(machine.home / "no-python"))


@pytest.mark.parametrize("damage", [_broken_json, _unknown_field, _missing_interpreter])
def test_a_broken_host_json_is_refused_before_anything_changes(
    machine: _Machine, damage: Callable[[_Machine], None]
) -> None:
    installed = machine.installed()
    _ = machine.release("rel-new")
    (machine.layout.releases_dir / "rel-new" / ".venv").symlink_to(sys.prefix)
    damage(machine)

    assert machine.refused_start()
    reply = machine.activate("rel-new")
    assert not reply.ok and reply.error and reply.current_release == "rel-now"

    assert machine.supervisor.calls == [] and machine.quiesced == []
    assert machine.installed() == installed
    status = machine.status()
    assert status.host_healthy and status.web_healthy and status.degraded == ()
    machine.stop()
    assert machine.refused_start()
    assert machine.installed() == installed


def test_a_start_beside_services_with_other_settings_is_refused(machine: _Machine) -> None:
    installed = machine.installed()
    assert machine.start() == ()  # nothing changed: a start is free to repeat
    machine.supervisor.calls.clear()
    machine.write(web_port=21390)
    error = machine.refused_start()
    other = "it runs with other settings than host.json has now"
    assert error == f"host: {other}; web: {other}. Run `meiva stop`, then `meiva start`"

    machine.write(web_port=21290)
    machine.port = 21381
    machine.write()
    assert machine.refused_start().startswith(f"host: {other}. Run")
    assert machine.supervisor.calls == [] and machine.installed() == installed


def test_a_start_brings_back_one_service_and_leaves_the_others_alone(machine: _Machine) -> None:
    machine.supervisor.set_status(ServiceRef(_WEB, _UID), ProcessStatus(ServiceState.STOPPED))
    assert machine.start() == ()
    acted = {(call.action, call.service.label) for call in machine.supervisor.calls}
    assert acted == {("reload", _WEB)}


@pytest.mark.parametrize("by_update", [False, True])
def test_a_sidecar_that_cannot_run_does_not_keep_the_host_down(
    machine: _Machine, by_update: bool
) -> None:
    indexer = {"memory_dir": str(machine.home / "memory"), "health_port": 21530}
    sidecars = {**TypeAdapter(dict[str, object]).validate_python(machine.deploy["sidecars"])}
    machine.write(sidecars={**sidecars, "memory-indexer": indexer})
    if by_update:
        (machine.release("rel-new") / ".venv").symlink_to(sys.prefix)
        reply = machine.activate("rel-new")
        assert reply.ok and reply.current_release == "rel-new", reply.error
        (line,) = reply.degraded
    else:
        machine.stop()
        (line,) = machine.start()
    assert line.startswith("memory-indexer: ") and "credentials_file" in line
    assert machine.state(_HOST) is machine.state(_BROWSER) is ServiceState.RUNNING


def test_a_sidecar_whose_unit_can_no_longer_be_made_stays_installed(machine: _Machine) -> None:
    credentials = machine.home / "credentials.env"
    _ = credentials.write_text("GEMINI_API_KEY=placeholder\n")
    credentials.chmod(0o600)
    indexer = {"memory_dir": str(machine.home / "memory"), "health_port": 21530}
    sidecars = {**TypeAdapter(dict[str, object]).validate_python(machine.deploy["sidecars"])}
    machine.credentials = credentials.name
    machine.write(sidecars={**sidecars, "memory-indexer": indexer})
    machine.stop()
    assert machine.start() == ()
    label = sidecar_plist_label("mini", "memory-indexer")
    before = machine.plist(label).read_bytes()

    machine.credentials = None
    machine.write()
    machine.stop()
    (line,) = machine.start()
    assert line.startswith("memory-indexer: ")
    assert machine.plist(label).read_bytes() == before


def test_a_start_removes_what_host_json_no_longer_names(machine: _Machine) -> None:
    sidecars = {**TypeAdapter(dict[str, object]).validate_python(machine.deploy["sidecars"])}
    machine.write(sidecars={**sidecars, "browser": None}, host_label="meiva.host.renamed")
    machine.stop()
    assert machine.start() == ()
    assert set(machine.installed()) == {"meiva.host.renamed", _WEB}


def _saying(release: Path, reply: str) -> None:
    """Give `release` an interpreter that answers `host preflight` with `reply`."""
    python = release / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    _ = python.write_text(
        '#!/bin/sh\nwhile [ "$1" != "--out" ]; do shift; done\n'
        f'printf "%s" {shlex.quote(reply)} > "$2"\n'
    )
    python.chmod(0o755)


def test_an_activation_installs_what_the_new_release_itself_defines(machine: _Machine) -> None:
    definition = {**plistlib.loads(machine.plist(_HOST).read_bytes()), "Nice": 5}
    made = plistlib.dumps(definition).decode()
    units = HostUnits(
        units=(RenderedUnit(kind="host", label=_HOST, plist=made),),
        launchers={"node_entry.py": "# of rel-new\n"},
        problems={},
    )
    _saying(machine.release("rel-new"), units.model_dump_json())
    reply = machine.activate("rel-new")
    assert reply.ok and reply.current_release == "rel-new", reply.error
    assert machine.installed() == {_HOST: made.encode()}
    assert (machine.layout.bin_dir / "node_entry.py").read_text() == "# of rel-new\n"


def test_an_activation_applies_host_json(machine: _Machine) -> None:
    (machine.release("rel-new") / ".venv").symlink_to(sys.prefix)
    machine.port = 21381
    machine.write(web_port=21390)
    reply = machine.activate("rel-new")
    assert reply.ok, reply.error
    assert machine.quiesced == ["http://127.0.0.1:21281/host-local/quiesce"]
    assert set(machine.probed) >= {"http://127.0.0.1:21381/healthz"}
    assert "21390" in machine.arguments(_WEB)
    machine.stop()
    assert machine.quiesced[1:] == ["http://127.0.0.1:21381/host-local/quiesce"]


def test_a_release_that_does_not_say_what_it_runs_is_not_activated(machine: _Machine) -> None:
    installed = machine.installed()
    _saying(machine.release("rel-new"), "<plist/>")
    reply = machine.activate("rel-new")
    assert reply.error is not None and "does not say which services it runs" in reply.error
    assert reply.current_release == "rel-now"
    assert machine.installed() == installed and machine.supervisor.calls == []


def _of_someone_else(machine: _Machine, label: str, *, home: Path) -> bytes:
    """A service with the shape of ours that runs from another Host home."""
    definition = plistlib.dumps(
        {
            "Label": label,
            "ProgramArguments": ["/py", f"{home}/bin/node_entry.py", "--home", str(home)],
        }
    )
    _ = machine.plist(label).write_bytes(definition)
    machine.supervisor.set_running(ServiceRef(label, _UID), 5000)
    return definition


def test_after_a_root_restart_a_stop_stops_what_runs_and_not_what_host_json_names(
    machine: _Machine,
) -> None:
    machine.port = 21381
    machine.write(host_label="meiva.host.renamed", web_label="meiva.web.renamed", web_port=21390)
    machine.restart_root()
    status = machine.status()
    assert status.host_healthy and status.web_healthy
    machine.stop()
    assert machine.supervisor.alive() == {}
    # The Host was asked where it answers, not where host.json says one would.
    assert machine.quiesced == ["http://127.0.0.1:21281/host-local/quiesce"]

    assert machine.start() == ()
    assert machine.supervisor.host().service.label == "meiva.host.renamed"
    assert set(machine.installed()) == {"meiva.host.renamed", "meiva.web.renamed", _BROWSER}


def test_a_label_once_written_by_mistake_costs_its_owner_nothing(machine: _Machine) -> None:
    label = "com.example.independent"
    content = _of_someone_else(machine, label, home=machine.user_home / "other")
    machine.write(web_label=label)
    machine.restart_root()
    machine.write(web_label=_WEB)
    (machine.release("rel-new") / ".venv").symlink_to(sys.prefix)
    reply = machine.activate("rel-new")
    assert reply.ok and reply.degraded == (), reply.error
    machine.stop()
    assert machine.start() == ()
    assert machine.plist(label).read_bytes() == content
    assert machine.state(label) is ServiceState.RUNNING


@pytest.mark.parametrize("which", ["host_label", "web_label"])
@pytest.mark.parametrize("loaded_only", [False, True])
def test_a_label_of_someone_else_is_refused_before_anything_changes(
    machine: _Machine, which: str, loaded_only: bool
) -> None:
    label = "com.example.independent"
    _ = _of_someone_else(machine, label, home=machine.user_home / "other")
    if loaded_only:
        machine.plist(label).unlink()
    machine.write(**{which: label})
    (machine.release("rel-new") / ".venv").symlink_to(sys.prefix)
    before = machine.installed()

    reply = machine.activate("rel-new")
    assert not reply.ok and reply.error is not None
    assert reply.error.startswith(f"{label}: a service that is not of this Host home")
    assert reply.current_release == "rel-now" and machine.supervisor.calls == []
    machine.stop()
    machine.supervisor.calls.clear()
    assert machine.refused_start() == reply.error
    assert machine.supervisor.calls == [] and machine.installed() == before
    assert machine.state(label) is ServiceState.RUNNING


def test_a_stop_names_a_running_service_whose_definition_says_nothing(machine: _Machine) -> None:
    _ = machine.plist(_BROWSER).write_text("<plist>")
    reply = stop_services(machine.root, RootLifecycleRequest(), effects=machine.effects)
    assert reply.ok
    (line,) = reply.degraded
    assert line.startswith(f"{_BROWSER}: it runs, and its definition does not say")


def _units(machine: _Machine) -> list[RenderedUnit]:
    return [
        RenderedUnit(kind=kind, label=label, plist=machine.plist(label).read_text())
        for kind, label in (("host", _HOST), ("web", _WEB), ("browser", _BROWSER))
    ]


type _Made = list[dict[str, str]]


def _answer(units: _Made) -> str:
    return json.dumps({"units": units, "launchers": {}, "problems": {}})


def _of_another_kind(units: _Made) -> _Made:
    return [units[0], {**units[1], "kind": "browser"}]


_DAMAGES: tuple[tuple[Callable[[_Made], _Made], str], ...] = (
    (lambda units: units[1:], "exactly one Host"),
    (lambda units: [*units, units[0]], "exactly one Host"),
    (lambda units: [*units, units[1]], "same kind or the same label"),
    (lambda units: [units[0], {**units[1], "label": _BROWSER}], "for another label"),
    (lambda units: [units[0], {**units[1], "plist": "<plist>"}], "value_error"),
    (_of_another_kind, "does not run from"),
)


@pytest.mark.parametrize(("damage", "why"), _DAMAGES)
def test_an_answer_that_cannot_be_installed_is_refused_before_anything_changes(
    machine: _Machine, damage: Callable[[_Made], _Made], why: str
) -> None:
    installed = machine.installed()
    units = [unit.model_dump() for unit in _units(machine)]
    _saying(machine.release("rel-new"), _answer(damage(units)))
    reply = machine.activate("rel-new")
    assert not reply.ok and reply.error is not None and why in reply.error
    assert reply.current_release == "rel-now"
    assert machine.installed() == installed and machine.supervisor.calls == []


def test_a_release_that_labels_the_host_otherwise_is_not_activated(machine: _Machine) -> None:
    units = [unit.model_dump() for unit in _units(machine)[:1]]
    _saying(machine.release("rel-new"), _answer(units))
    machine.write(host_label="meiva.host.renamed")
    reply = machine.activate("rel-new")
    assert reply.error == f"rel-new labels the Host {_HOST}, not as host.json does"
    assert machine.supervisor.calls == []


def test_one_operation_goes_by_one_host_json(machine: _Machine) -> None:
    render = machine.effects.render_units

    def edited_meanwhile(config: RootConfig, release: Path, run: SubprocessRunner) -> HostUnits:
        made = render(config, release, run)
        machine.write(web_port=21390)
        return made

    machine.stop()
    machine.supervisor.calls.clear()
    machine.effects = replace(machine.effects, render_units=edited_meanwhile)
    assert "host.json was edited while it was read" in machine.refused_start()
    assert machine.supervisor.calls == []


def test_a_host_left_from_before_the_switch_is_not_taken_for_the_active_release(
    machine: _Machine,
) -> None:
    release = machine.release("rel-new")
    (release / ".venv").symlink_to(sys.prefix)
    atomic_symlink(machine.layout.current_link, release)

    status = machine.status()
    assert not status.host_healthy and not status.web_healthy
    assert f"host: the Host serves commit {_SHA}, not {_NEW_SHA}" in status.degraded
    assert "browser: it runs rel-now, not rel-new" in status.degraded
    error = machine.refused_start()
    assert error.startswith("host: it runs rel-now, not rel-new; web: it runs rel-now, not rel-new")
    assert machine.supervisor.calls == []

    machine.stop()
    assert machine.start() == ()
    assert machine.supervisor.host().commit == _NEW_SHA
    assert machine.status().host_healthy


def test_a_host_that_was_asked_to_stop_is_not_taken_for_one_that_works(machine: _Machine) -> None:
    machine.supervisor.host().quiescing = True
    status = machine.status()
    assert not status.host_healthy
    assert "host: the Host starts no new turns: it was asked to stop" in status.degraded
    assert "host: it starts no new turns" in machine.refused_start()
    machine.stop()
    assert machine.start() == ()


def test_how_a_definition_is_written_is_not_a_setting(machine: _Machine) -> None:
    path = machine.plist(_HOST)
    loaded = object_of(plistlib.loads, path.read_bytes())
    assert is_object_dict(loaded)
    _ = path.write_bytes(plistlib.dumps(loaded, fmt=plistlib.FMT_BINARY))
    assert machine.start() == ()

    machine.stop()
    proxies = (("HTTPS_PROXY", "http://proxy.invalid:8080"), ("NO_PROXY", "localhost"))
    machine.write(env=dict(proxies))
    assert machine.start() == ()
    before = machine.installed()
    machine.write(env=dict(reversed(proxies)))
    assert machine.start() == ()
    assert machine.installed() == before


@pytest.mark.parametrize(
    "deploy",
    [
        {"env": {"HTTPS_PROXY": " http://user:Q7X8F@proxy.invalid"}},
        {"env": {"HTTPS_PROXY": {"url": "http://user:Q7X8F@proxy.invalid"}}},
        {"env": "http://user:Q7X8F@proxy.invalid"},
        {"web_port": "http://user:Q7X8F@proxy.invalid"},
    ],
)
def test_a_refused_value_is_named_and_not_repeated(
    machine: _Machine, deploy: dict[str, object]
) -> None:
    (machine.release("rel-new") / ".venv").symlink_to(sys.prefix)
    machine.write(**deploy)
    preflight = default_run_subprocess(
        [
            *(sys.executable, "-m", "meiva_meta_harness.deploy_tools", "host", "preflight"),
            *("--home", str(machine.home), "--out", str(machine.home / "units.json")),
        ],
        None,
    )
    said = [machine.refused_start(), str(machine.activate("rel-new").error), preflight[1]]
    assert preflight[0] == 1
    for text in said:
        assert "Q7X8F" not in text and f"deploy.{next(iter(deploy))}" in text


def test_a_host_json_that_is_no_json_is_named_and_not_repeated(machine: _Machine) -> None:
    _ = (machine.home / "host.json").write_text('{"deploy": "http://user:Q7X8F@proxy.invalid"')
    error = machine.refused_start()
    assert "Q7X8F" not in error and "Invalid JSON" in error and "line 1" in error
