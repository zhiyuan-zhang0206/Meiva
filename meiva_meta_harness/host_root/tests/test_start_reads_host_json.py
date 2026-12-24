"""A start and an activation run what the release makes of `host.json` at that moment.

`host.json`, the release's `host preflight` and the unit files are real; launchd is not.
"""

import json
import plistlib
import shlex
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from base.api_contracts.host.health import HOST_NAME, HostHealth
from base.api_contracts.host.root import RootActivateRequest, RootLifecycleRequest
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessStatus,
    ServiceRef,
    ServiceState,
)
from meiva_meta_harness.host.system.tests.fake_process_supervisor import FakeProcessSupervisor
from meiva_meta_harness.host_deploy import (
    HostLayout,
    HostUnits,
    RenderedUnit,
    atomic_symlink,
    default_run_subprocess,
    sidecar_plist_label,
)
from meiva_meta_harness.host_root.config import LiveConfig, load_root_config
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
_SHA = "a" * 40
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
        release = self.release("rel-now")
        (release / ".venv").symlink_to(sys.prefix)
        atomic_symlink(self.layout.current_link, release)
        read = partial(load_root_config, self.home, user_home=self.user_home)
        self.live = LiveConfig(read(), read)
        self.supervisor = FakeProcessSupervisor()
        self.probed: list[str] = []
        self.quiesced: list[str] = []
        mono = [0.0]
        self.effects = RootEffects(
            supervisor=self.supervisor,
            uid=_UID,
            run_subprocess=default_run_subprocess,
            probe_health=self._health,
            probe_url=lambda url, _timeout: self.probed.append(url) is None,
            http_post=self._post,
            clock=lambda: datetime(2026, 12, 24, tzinfo=UTC),
            monotonic=lambda: mono[0],
            sleep=lambda s: mono.__setitem__(0, mono[0] + s),
        )
        assert self.start() == ()
        self.supervisor.calls.clear()
        self.probed.clear()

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

    def release(self, name: str, *, sha: str = _SHA) -> Path:
        release = self.layout.releases_dir / name
        release.mkdir(parents=True)
        record = ReleaseRecord(sha, 1, "2026-12-24T00:00:00+00:00").to_json()
        _ = (release / RELEASE_RECORD).write_text(record)
        return release

    def _health(self, url: str, _timeout: float) -> HostHealth | None:
        self.probed.append(url)
        running = self.state(str(self.deploy["host_label"])) is ServiceState.RUNNING
        return HostHealth(name=HOST_NAME, home=str(self.home), sha=_SHA) if running else None

    def _post(
        self, url: str, _body: Mapping[str, object], _token: str | None, _timeout: float
    ) -> tuple[int, dict[str, object]]:
        self.quiesced.append(url)
        return 200, {"ok": True, "quiescing": True, "drained": True, "running_turns": 0}

    def state(self, label: str) -> ServiceState:
        return self.supervisor.current(ServiceRef(label, _UID)).state

    def plist(self, label: str) -> Path:
        return self.agents / f"{label}.plist"

    def arguments(self, label: str) -> str:
        return str(_ARGS.validate_python(plistlib.loads(self.plist(label).read_bytes())))

    def installed(self) -> dict[str, bytes]:
        return {path.stem: path.read_bytes() for path in self.agents.iterdir()}

    def start(self) -> tuple[str, ...]:
        reply = start_services(self.live, RootLifecycleRequest(), effects=self.effects)
        assert reply.ok, reply.error
        return reply.degraded

    def refused_start(self) -> str:
        reply = start_services(self.live, RootLifecycleRequest(), effects=self.effects)
        assert not reply.ok and reply.error is not None and reply.stopped_or_started == ()
        return reply.error

    def stop(self) -> None:
        reply = stop_services(self.live.running, RootLifecycleRequest(), effects=self.effects)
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
    reply = activate_release(
        machine.live, RootActivateRequest(release_id="rel-new"), effects=machine.effects
    )
    assert not reply.ok and reply.error and reply.current_release == "rel-now"

    assert machine.supervisor.calls == [] and machine.quiesced == []
    assert machine.installed() == installed
    status = get_root_status(
        machine.live.running, effects=machine.effects, root_pid=1, root_sha=None
    )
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
    assert error.startswith("host, web: running with other settings")
    assert "`meiva stop`, then `meiva start`" in error

    machine.write(web_port=21290)
    machine.port = 21381
    machine.write()
    assert machine.refused_start().startswith("host: running with other settings")
    assert machine.supervisor.calls == [] and machine.installed() == installed


def test_a_start_brings_back_one_service_and_leaves_the_others_alone(machine: _Machine) -> None:
    machine.supervisor.set_status(ServiceRef(_WEB, _UID), ProcessStatus(ServiceState.STOPPED))
    assert machine.start() == ()
    acted = {(call.action, call.service.label) for call in machine.supervisor.calls}
    assert acted == {("install", _WEB), ("reload", _WEB)}


@pytest.mark.parametrize("by_update", [False, True])
def test_a_sidecar_that_cannot_run_does_not_keep_the_host_down(
    machine: _Machine, by_update: bool
) -> None:
    indexer = {"memory_dir": str(machine.home / "memory"), "health_port": 21530}
    sidecars = {**TypeAdapter(dict[str, object]).validate_python(machine.deploy["sidecars"])}
    machine.write(sidecars={**sidecars, "memory-indexer": indexer})
    if by_update:
        (machine.release("rel-new") / ".venv").symlink_to(sys.prefix)
        reply = activate_release(
            machine.live, RootActivateRequest(release_id="rel-new"), effects=machine.effects
        )
        assert reply.ok and reply.current_release == "rel-new", reply.error
        # No launchd runs a web server here.
        (line,) = (one for one in reply.degraded if not one.startswith("web: "))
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
    units = HostUnits(
        units=(RenderedUnit(kind="host", label=_HOST, plist="<made by rel-new/>"),),
        launchers={"node_entry.py": "# of rel-new\n"},
        problems={},
    )
    _saying(machine.release("rel-new"), units.model_dump_json())
    reply = activate_release(
        machine.live, RootActivateRequest(release_id="rel-new"), effects=machine.effects
    )
    assert reply.ok and reply.current_release == "rel-new", reply.error
    assert machine.installed() == {_HOST: b"<made by rel-new/>"}
    assert (machine.layout.bin_dir / "node_entry.py").read_text() == "# of rel-new\n"


def test_an_activation_applies_host_json(machine: _Machine) -> None:
    (machine.release("rel-new") / ".venv").symlink_to(sys.prefix)
    machine.port = 21381
    machine.write(web_port=21390)
    reply = activate_release(
        machine.live, RootActivateRequest(release_id="rel-new"), effects=machine.effects
    )
    assert reply.ok, reply.error
    assert machine.quiesced == ["http://127.0.0.1:21281/host-local/quiesce"]
    assert set(machine.probed) >= {"http://127.0.0.1:21381/healthz"}
    assert "21390" in machine.arguments(_WEB)
    machine.stop()
    assert machine.quiesced[1:] == ["http://127.0.0.1:21381/host-local/quiesce"]


def test_a_release_that_does_not_say_what_it_runs_is_not_activated(machine: _Machine) -> None:
    installed = machine.installed()
    _saying(machine.release("rel-new"), "<plist/>")
    reply = activate_release(
        machine.live, RootActivateRequest(release_id="rel-new"), effects=machine.effects
    )
    assert reply.error is not None and "does not say which services it runs" in reply.error
    assert reply.current_release == "rel-now"
    assert machine.installed() == installed and machine.supervisor.calls == []
