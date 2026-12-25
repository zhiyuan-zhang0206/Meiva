from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path

import pytest

# meiva:note
# The waits a probe spends, recorded instead of slept: `sleep` moves the monotonic reading, so a
# poll loop reaches its deadline, and the test can read what it slept on. `meiva_meta_harness.host` may not
# import `base.clock` (that edge would close the cycle `clock -> config -> ... -> host`), so this
# test keeps its own double of the two verbs.
from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of
from base.paths import repo_root
from meiva_meta_harness.host.permissions_helper.client import (
    PermissionsHelperError,
    RequestGrantsResult,
    SpawnResult,
)
from meiva_meta_harness.host.permissions_helper.grants import probe
from meiva_meta_harness.host.permissions_helper.grants.catalog import (
    ACCESSIBILITY_ITEM,
    AUTOMATION_ITEMS,
    SCREEN_ITEM,
    Grant,
)


class RecordedWaits:
    def __init__(self, start: float = 0.0) -> None:
        self._now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self._now += seconds


class FakeHelper:
    def __init__(
        self,
        *,
        codes: dict[str, int],
        screen: bool = True,
        ax: bool = True,
        request_capable: bool = True,
    ) -> None:
        self._codes = codes
        self._screen = screen
        self._ax = ax
        self._request_capable = request_capable
        self.spawned: list[list[str]] = []
        self.signalled: list[tuple[str, int]] = []

    def ping(self) -> dict[str, object]:
        return {
            "preflight_screen": self._screen,
            "ax_trusted": self._ax,
            "request_grants_v1": self._request_capable,
        }

    def request_grants(self) -> RequestGrantsResult:
        return {"screen_recording": self._screen, "accessibility": self._ax}

    def session_has(self, name: str) -> bool:
        return True

    def signal_session(self, *, name: str, sig: int) -> bool:
        self.signalled.append((name, sig))
        return True

    def spawn_process(
        self,
        name: str,
        argv: list[str],
        env: dict[str, str],
        cwd: str,
        stdout: str,
        stderr: str,
    ) -> SpawnResult:
        self.spawned.append(list(argv))
        raw_services = object_of(json.loads, argv[2])
        assert is_object_list(raw_services)
        services: list[str] = []
        for item in raw_services:
            assert isinstance(item, str)
            services.append(item)
        Path(argv[3]).write_text(
            json.dumps({service: {"code": self._codes[service]} for service in services})
        )
        return {"pid": 4242, "reused": False, "create_time": 123.5}


class DeadHelper:
    def session_has(self, name: str) -> bool:
        return False

    def signal_session(self, *, name: str, sig: int) -> bool:
        raise PermissionsHelperError("socket refused the connection")

    def ping(self) -> dict[str, object]:
        raise PermissionsHelperError("socket refused the connection")

    def request_grants(self) -> RequestGrantsResult:
        raise PermissionsHelperError("socket refused the connection")

    def spawn_process(
        self,
        name: str,
        argv: list[str],
        env: dict[str, str],
        cwd: str,
        stdout: str,
        stderr: str,
    ) -> SpawnResult:
        raise PermissionsHelperError("socket refused the connection")


def _codes(value: int) -> dict[str, int]:
    return dict.fromkeys(probe.PREFLIGHT_SERVICES, value)


def test_the_probe_reads_every_catalog_service_through_one_child(tmp_path: Path) -> None:
    helper = FakeHelper(codes=_codes(0))
    result = probe.probe(
        helper, python=sys.executable, workdir=tmp_path, run_id="r1", env={}, timers=RecordedWaits()
    )
    assert len(helper.spawned) == 1
    assert result.helper_reachable
    assert all(grant is Grant.GRANTED for grant in result.grants.values())
    assert set(result.grants) == set(probe.PREFLIGHT_SERVICES)


def test_preflight_words_map_onto_the_grant_vocabulary(tmp_path: Path) -> None:
    helper = FakeHelper(codes=_codes(2))
    result = probe.probe(
        helper, python=sys.executable, workdir=tmp_path, run_id="r2", env={}, timers=RecordedWaits()
    )
    assert all(grant is Grant.NOT_DETERMINED for grant in result.grants.values())


def test_a_grant_the_record_holds_and_the_helper_has_not_read_is_stale(tmp_path: Path) -> None:
    helper = FakeHelper(codes=_codes(0), screen=False, ax=True)
    result = probe.probe(
        helper, python=sys.executable, workdir=tmp_path, run_id="r3", env={}, timers=RecordedWaits()
    )
    assert result.grant_for(SCREEN_ITEM) is Grant.STALE
    assert result.grant_for(ACCESSIBILITY_ITEM) is Grant.GRANTED
    assert result.grant_for(AUTOMATION_ITEMS[0]) is Grant.UNKNOWN


def test_a_helper_that_does_not_answer_is_unavailable_not_denied(tmp_path: Path) -> None:
    result = probe.probe(
        DeadHelper(),
        workdir=tmp_path,
        run_id="r4",
        env={},
        timers=RecordedWaits(),
        python=sys.executable,
    )
    assert not result.helper_reachable
    assert result.grants == {}
    assert "launchctl" in result.diagnostic


def test_an_old_helper_build_is_a_setup_error_the_caller_must_fix(tmp_path: Path) -> None:
    class OldHelper(FakeHelper):
        def spawn_process(
            self,
            name: str,
            argv: list[str],
            env: dict[str, str],
            cwd: str,
            stdout: str,
            stderr: str,
        ) -> SpawnResult:
            raise PermissionsHelperError("unknown method: spawn")

    with pytest.raises(probe.PermissionsProbeError) as caught:
        probe.probe(
            OldHelper(codes=_codes(0)),
            python=sys.executable,
            workdir=tmp_path,
            run_id="r5",
            env={},
            timers=RecordedWaits(),
        )
    assert "rebuild" in str(caught.value)


def test_a_probe_child_that_never_writes_times_out(tmp_path: Path) -> None:
    class Silent(FakeHelper):
        def spawn_process(
            self,
            name: str,
            argv: list[str],
            env: dict[str, str],
            cwd: str,
            stdout: str,
            stderr: str,
        ) -> SpawnResult:
            return {"pid": 1, "reused": False, "create_time": 123.5}

    helper = Silent(codes=_codes(0))
    with pytest.raises(probe.PermissionsProbeError, match="produced no result"):
        probe.run_preflight(
            helper,
            python=sys.executable,
            workdir=tmp_path,
            run_id="r6",
            env={},
            services=("kTCCServiceScreenCapture",),
            wait_s=0.0,
            timers=RecordedWaits(),
        )

    assert helper.signalled == [("tcc-preflight-r6", signal.SIGKILL)]


@pytest.mark.requires_host("darwin")
def test_apple_event_child_bounds_osascript(tmp_path: Path) -> None:
    result = tmp_path / "apple-event.result"
    subprocess.run(  # noqa: S603 — local script runs a delay without requesting grants
        [
            sys.executable,
            "meiva_meta_harness/host/permissions_helper/grants/children/apple_event.py",
            "delay 60",
            str(result),
            "0.2",
        ],
        cwd=repo_root(),
        check=True,
        timeout=5,
    )
    assert result.read_text().startswith("error TimeoutExpired:")
