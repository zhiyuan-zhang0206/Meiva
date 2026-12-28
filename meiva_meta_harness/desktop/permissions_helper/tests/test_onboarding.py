from __future__ import annotations

import json
import signal
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from base.clock.tests.fakes import clock_at
from base.clock.tests.manual_timers import ManualTimers
from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of
from meiva_meta_harness.desktop.permissions_helper import lifecycle, onboarding
from meiva_meta_harness.host.permissions_helper.client import (
    PermissionsHelperError,
    PingResult,
    RequestGrantsResult,
    SpawnResult,
)
from meiva_meta_harness.host.permissions_helper.grants import gate, triggers
from meiva_meta_harness.host.permissions_helper.grants.catalog import (
    CATALOG,
    PREFLIGHT_SERVICES,
    Grant,
)
from meiva_meta_harness.host.permissions_helper.grants.triggers import FOLDER_PATHS

NOW = datetime(2026, 10, 17, 8, 0, tzinfo=UTC)
RUN = "run-7731"


class FakeHelper:
    def __init__(
        self,
        codes: dict[str, int],
        *,
        screen: bool = True,
        ax: bool = True,
        request_capable: bool = True,
        request_fails: bool = False,
    ) -> None:
        self.codes = codes
        self.screen = screen
        self.ax = ax
        self.request_capable = request_capable
        self.request_fails = request_fails
        self.spawns: list[list[str]] = []
        self.children: list[list[str]] = []
        self.requests = 0

    def ping(self) -> PingResult:
        return {
            "pong": True,
            "preflight_screen": self.screen,
            "ax_trusted": self.ax,
            "request_grants_v1": self.request_capable,
        }

    def request_grants(self) -> RequestGrantsResult:
        self.requests += 1
        if self.request_fails:
            raise PermissionsHelperError("socket went away mid-call")
        return {"screen_recording": self.screen, "accessibility": self.ax}

    def session_has(self, name: str) -> bool:
        return False

    def signal_session(self, *, name: str, sig: int) -> bool:
        raise AssertionError(f"unexpected signal {sig} to finished child {name}")

    def spawn_process(
        self,
        name: str,
        argv: list[str],
        env: dict[str, str],
        cwd: str,
        stdout: str,
        stderr: str,
    ) -> SpawnResult:
        child = Path(argv[1]).name
        if child == "folder_touch.py":
            # meiva:note
            # The trigger child of a folder item runs for real against the test home: it lists
            # the folder and writes what happened where the gate reads it.
            self.children.append(list(argv))
            subprocess.run(argv, check=True)  # noqa: S603
            return {"pid": 1, "reused": False, "create_time": 123.5}
        if child == "apple_event.py":
            # meiva:note
            # An Automation child needs osascript and a person at a macOS dialog, which a test
            # host has neither of: the helper reports the dialog as accepted.
            self.children.append(list(argv))
            Path(argv[3]).write_text("granted")
            return {"pid": 1, "reused": False, "create_time": 123.5}
        self.spawns.append(list(argv))
        raw_services = object_of(json.loads, argv[2])
        assert is_object_list(raw_services)
        payload: dict[str, dict[str, int]] = {}
        for service in raw_services:
            assert isinstance(service, str)
            payload[service] = {"code": self.codes[service]}
        Path(argv[3]).write_text(json.dumps(payload))
        return {"pid": 1, "reused": False, "create_time": 123.5}


class DeadHelper:
    def session_has(self, name: str) -> bool:
        return False

    def signal_session(self, *, name: str, sig: int) -> bool:
        raise PermissionsHelperError("no socket")

    def ping(self) -> PingResult:
        raise PermissionsHelperError("no socket")

    def request_grants(self) -> RequestGrantsResult:
        raise PermissionsHelperError("no socket")

    def spawn_process(
        self,
        name: str,
        argv: list[str],
        env: dict[str, str],
        cwd: str,
        stdout: str,
        stderr: str,
    ) -> SpawnResult:
        raise PermissionsHelperError("no socket")


def _codes(value: int) -> dict[str, int]:
    return dict.fromkeys(PREFLIGHT_SERVICES, value)


def host(tmp_path: Path, *, client: FakeHelper | DeadHelper | None = None) -> onboarding.GateHost:
    for subpath in FOLDER_PATHS.values():
        (tmp_path / subpath).mkdir(parents=True, exist_ok=True)
    return onboarding.GateHost(
        python=sys.executable,
        client=client if client is not None else FakeHelper(_codes(0)),
        env={},
        workdir=tmp_path / "scratch",
        home=tmp_path,
        record_path=tmp_path / gate.RECORD_NAME,
        timers=ManualTimers(),
    )


def test_check_probes_and_remembers_what_it_saw(tmp_path: Path) -> None:
    seat = host(tmp_path)
    report = onboarding.check(host=seat, now=NOW, run_id=RUN)
    assert report.state is gate.GateState.COMPLETE
    stored = gate.read_record(seat.record_path)
    assert stored is not None
    assert stored.state is gate.GateState.COMPLETE
    assert stored.grants["screen-recording"] is Grant.GRANTED


def test_a_deferred_host_stays_deferred_across_checks(tmp_path: Path) -> None:
    seat = host(tmp_path, client=FakeHelper(_codes(2)))
    onboarding.defer(host=seat, now=NOW)
    report = onboarding.check(host=seat, now=NOW, run_id=RUN)
    assert report.state is gate.GateState.DEFERRED
    assert report.restricted


def test_an_unreachable_helper_is_reported_as_unavailable(tmp_path: Path) -> None:
    report = onboarding.check(host=host(tmp_path, client=DeadHelper()), now=NOW, run_id=RUN)
    assert report.state is gate.GateState.UNAVAILABLE


def test_the_first_pass_asks_both_desktop_grants_and_each_folder(tmp_path: Path) -> None:
    helper = FakeHelper(_codes(2), screen=False, ax=False)
    seat = host(tmp_path, client=helper)

    onboarding.onboard(host=seat, clock=clock_at(NOW), run_id=RUN)

    asked = {argv[2] for argv in helper.children}
    assert helper.requests == 1
    assert {str(tmp_path / FOLDER_PATHS[item]) for item in FOLDER_PATHS} == asked
    assert len(helper.spawns) == 2


def test_the_request_outcome_is_not_its_own_evidence(tmp_path: Path) -> None:
    seat = host(tmp_path, client=FakeHelper(_codes(2), screen=False, ax=False))
    report = onboarding.onboard(host=seat, clock=clock_at(NOW), run_id=RUN)
    assert report.state is gate.GateState.ACTION_REQUIRED
    assert report.grant_for("desktop-folder") is Grant.NOT_DETERMINED
    assert report.grant_for("screen-recording") is Grant.NOT_DETERMINED


def test_a_denied_grant_is_not_asked_again_until_a_person_asks(tmp_path: Path) -> None:
    codes = _codes(2)
    helper = FakeHelper(codes, screen=False, ax=False)
    seat = host(tmp_path, client=helper)
    first = onboarding.onboard(host=seat, clock=clock_at(NOW), run_id=RUN)
    assert helper.requests == 1
    assert first.grant_for("screen-recording") is Grant.NOT_DETERMINED

    codes.update(_codes(1))
    second = onboarding.onboard(host=seat, clock=clock_at(NOW), run_id=RUN)
    assert helper.requests == 1
    assert second.grant_for("screen-recording") is Grant.DENIED
    assert [item.id for item in second.manual()] == [
        "screen-recording",
        "accessibility",
        "desktop-folder",
        "documents-folder",
        "downloads-folder",
    ]

    onboarding.onboard(host=seat, clock=clock_at(NOW), run_id=RUN, automatic=False)
    assert helper.requests == 2


def test_a_stale_helper_is_never_asked_even_by_the_manual_pass(tmp_path: Path) -> None:
    helper = FakeHelper(_codes(0), screen=False, ax=False)
    seat = host(tmp_path, client=helper)
    report = onboarding.onboard(host=seat, clock=clock_at(NOW), run_id=RUN, automatic=False)
    assert helper.requests == 0
    assert report.grant_for("screen-recording") is Grant.STALE


def test_a_failed_request_is_reported_rather_than_crashing_the_start(tmp_path: Path) -> None:
    helper = FakeHelper(_codes(2), screen=False, ax=False, request_fails=True)
    seat = host(tmp_path, client=helper)
    report = onboarding.onboard(host=seat, clock=clock_at(NOW), run_id=RUN)
    assert helper.requests == 1
    assert "socket went away mid-call" in report.diagnostic
    assert report.state is gate.GateState.ACTION_REQUIRED


def test_trigger_timeout_signals_the_named_child(tmp_path: Path) -> None:
    signalled: list[tuple[str, int]] = []

    class Running(FakeHelper):
        def spawn_process(self, *args: object, **kwargs: object) -> SpawnResult:
            return {"pid": 1, "reused": False, "create_time": 123.5}

        def session_has(self, name: str) -> bool:
            return True

        def signal_session(self, *, name: str, sig: int) -> bool:
            signalled.append((name, sig))
            return True

    item = next(item for item in CATALOG if item.id == "desktop-folder")
    verdict = triggers.request_item(
        Running(_codes(2)),
        item,
        workdir=tmp_path,
        run_id=RUN,
        env={},
        python=sys.executable,
        home=tmp_path,
        timeout_s=0.5,
        timers=ManualTimers(),
    )
    assert verdict == "unresolved (timed out)"
    assert signalled == [(f"meiva-permissions-{RUN}-{item.id}", signal.SIGKILL)]


def test_check_compares_installed_build_to_injected_sources_without_updating(
    tmp_path: Path,
) -> None:
    source = tmp_path / "swift" / "main.swift"
    source.parent.mkdir()
    _ = source.write_text("original")
    sources = lifecycle.HelperSources(swift_dir=source.parent)
    installed = lifecycle.source_content_hash(sources)
    app_dir = tmp_path / "helper"
    app_dir.mkdir()
    record = app_dir / "build-state.json"
    original = json.dumps({"source_hash": installed, "dr": "test", "signed_at": NOW.isoformat()})
    _ = record.write_text(original)
    seat = replace(host(tmp_path), app_dir=app_dir, sources=sources)

    current = onboarding.check(host=seat, now=NOW, run_id=RUN)
    assert current.installed_source_hash == current.expected_source_hash == installed
    assert not current.helper_outdated

    _ = source.write_text("changed")
    changed = onboarding.check(host=seat, now=NOW, run_id="changed")
    assert changed.complete and changed.helper_outdated
    assert changed.installed_source_hash == installed
    assert changed.expected_source_hash == lifecycle.source_content_hash(sources) != installed
    assert record.read_text() == original
