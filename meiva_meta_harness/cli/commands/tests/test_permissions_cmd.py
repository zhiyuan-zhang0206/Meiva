from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

from base.clock.ids import new_uuid
from base.clock.tests.fakes import clock_at
from base.clock.tests.manual_timers import ManualTimers
from base.clock.tests.seeded_rng import seeded_rng
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.paths import permissions_helper_app_dir
from meiva_meta_harness.cli.commands import permissions as cmd
from meiva_meta_harness.cli.database.runtime import CommandRuntime
from meiva_meta_harness.cli.database.tests.command_inputs import command_runtime as command_runtime
from meiva_meta_harness.desktop.permissions_helper import lifecycle
from meiva_meta_harness.desktop.permissions_helper.onboarding import GateHost
from meiva_meta_harness.desktop.permissions_helper.tests.scripted_helper import serve
from meiva_meta_harness.host.permissions_helper.client import PermissionsHelperClient
from meiva_meta_harness.host.permissions_helper.grants import gate
from meiva_meta_harness.host.permissions_helper.grants.catalog import (
    CATALOG,
    PING_KEYS,
    PREFLIGHT_SERVICES,
    Grant,
)
from meiva_meta_harness.host.permissions_helper.grants.probe import (
    RequestGrantsResult,
)
from meiva_meta_harness.host.permissions_helper.grants.triggers import FOLDER_PATHS

NOW = datetime(2026, 10, 17, 9, 0, tzinfo=UTC)
RUN = "run-7731"


def _args(**kwargs: object) -> argparse.Namespace:
    base: dict[str, object] = {"permissions_cmd": "status", "json": False, "timeout": 90.0}
    base.update(kwargs)
    return argparse.Namespace(**base)


class FakeHelper:
    def __init__(self, **overrides: Grant) -> None:
        self._codes = dict.fromkeys(PREFLIGHT_SERVICES, 0)
        self._booleans = dict.fromkeys(PING_KEYS, True)
        for item_id, grant in overrides.items():
            item = next(row for row in CATALOG if row.id == item_id)
            if item.ping_key:
                self._booleans[item.ping_key] = grant is Grant.GRANTED
            code = {Grant.GRANTED: 0, Grant.DENIED: 1, Grant.NOT_DETERMINED: 2}[grant]
            for service in item.services:
                self._codes[service] = code
        self.requests = 0
        self.children: list[tuple[dict[str, str], str]] = []
        self.folders: list[str] = []

    def ping(self) -> Mapping[str, object]:
        return {
            "pong": True,
            "request_grants_v1": True,
            **self._booleans,
        }

    def request_grants(self) -> RequestGrantsResult:
        self.requests += 1
        self._codes = dict.fromkeys(PREFLIGHT_SERVICES, 0)
        self._booleans = dict.fromkeys(PING_KEYS, True)
        return {
            "screen_recording": True,
            "accessibility": True,
        }

    def session_has(self, name: str) -> bool:
        return False

    def signal_session(self, *, name: str, sig: int) -> bool:
        raise AssertionError(f"unexpected signal {sig} for {name}")

    def spawn_process(
        self,
        name: str,
        argv: list[str],
        env: dict[str, str],
        cwd: str,
        stdout: str,
        stderr: str,
    ) -> Mapping[str, object]:
        self.children.append((env, cwd))
        if Path(argv[1]).name == "folder_touch.py":
            self.folders.append(argv[2])
            Path(argv[3]).write_text("granted")
            return {"pid": 1, "reused": False}
        raw_services = object_of(json.loads, argv[2])
        assert is_object_list(raw_services)
        services: list[str] = []
        for service in raw_services:
            assert isinstance(service, str)
            services.append(service)
        Path(argv[3]).write_text(
            json.dumps({service: {"code": self._codes[service]} for service in services})
        )
        return {"pid": 1, "reused": False}


def _host(tmp_path: Path, **overrides: Grant) -> tuple[GateHost, FakeHelper]:
    helper = FakeHelper(**overrides)
    seat = GateHost(
        python=sys.executable,
        client=helper,
        env={},
        workdir=tmp_path / "scratch",
        home=tmp_path,
        record_path=tmp_path / gate.RECORD_NAME,
        timers=ManualTimers(),
    )
    return seat, helper


def test_status_exits_nonzero_while_something_is_missing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seat, _ = _host(tmp_path, **{"screen-recording": Grant.DENIED})
    assert cmd.dispatch(_args(), host=seat, clock=clock_at(NOW), run_id=RUN) == 1
    assert "Screen Recording" in capsys.readouterr().out


def test_the_cli_onboard_is_the_manual_pass(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seat, helper = _host(tmp_path, **{"screen-recording": Grant.DENIED})
    assert (
        cmd.dispatch(_args(permissions_cmd="onboard"), host=seat, clock=clock_at(NOW), run_id=RUN)
        == 0
    )
    assert helper.requests == 1
    assert "Every required authorization is granted." in capsys.readouterr().out


# meiva:note
# The folders a manual pass asks are the account's, taken from the session of the invocation: the
# session's home is a directory the Meiva home is not inside.
def test_the_manual_pass_asks_the_folders_of_the_session_account(
    command_runtime: CommandRuntime, tmp_path: Path
) -> None:
    helper = FakeHelper(**{"desktop-folder": Grant.NOT_DETERMINED})
    runtime = replace(
        command_runtime,
        home=tmp_path / "meiva-home",
        helper=serve(cast("PermissionsHelperClient", helper)),
    )
    args = _args(permissions_cmd="onboard")
    args.runtime = runtime

    cmd.run(args)

    assert helper.folders == [str(runtime.session.user_home / FOLDER_PATHS["desktop-folder"])]
    run_id = new_uuid(seeded_rng()).hex
    workdir = runtime.home / "permissions-onboarding"
    assert (workdir / f"desktop-folder-{run_id}-ask.result").exists()
    stored = gate.read_record(gate.record_path(runtime.home))
    assert stored is not None
    assert stored.checked_at == runtime.clock.now()


# meiva:note
# `meiva permissions defer` records the instant of the invocation's own clock.
def test_defer_records_the_instant_of_the_invocation_clock(
    command_runtime: CommandRuntime, tmp_path: Path
) -> None:
    runtime = replace(
        command_runtime,
        home=tmp_path / "meiva-home",
        helper=serve(cast("PermissionsHelperClient", FakeHelper())),
    )
    args = _args(permissions_cmd="defer")
    args.runtime = runtime

    assert cmd.run(args) == 0

    stored = gate.read_record(gate.record_path(runtime.home))
    assert stored is not None
    assert stored.state is gate.GateState.DEFERRED
    assert stored.checked_at == runtime.clock.now()


def test_complete_status_still_reports_an_outdated_build(
    command_runtime: CommandRuntime, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    helper = FakeHelper()
    runtime = replace(
        command_runtime,
        home=tmp_path / "meiva-home",
        helper=serve(cast("PermissionsHelperClient", helper)),
    )
    app_dir = permissions_helper_app_dir(home=runtime.home)
    app_dir.mkdir(parents=True)
    installed = "a" * 64
    expected = lifecycle.source_content_hash()
    _ = (app_dir / "build-state.json").write_text(
        json.dumps({"source_hash": installed, "dr": "test", "signed_at": NOW.isoformat()})
    )
    assert cmd.run(_args(runtime=runtime)) == 0
    text = capsys.readouterr().out
    assert "outdated" in text
    assert installed[:12] in text and expected[:12] in text
    assert "meiva permissions update-helper" in text and "meiva start" in text

    assert cmd.run(_args(runtime=runtime, json=True)) == 0
    payload = object_of(json.loads, capsys.readouterr().out)
    assert is_object_dict(payload)
    assert payload["state"] == "complete"
    assert payload["helper_outdated"] is True
    assert payload["installed_source_hash"] == installed
    assert payload["expected_source_hash"] == expected
    assert helper.requests == 0


@pytest.mark.parametrize("as_json", [False, True])
def test_update_helper_forwards_runtime_and_exit_code(
    command_runtime: CommandRuntime, as_json: bool
) -> None:
    calls: list[tuple[Path, Path, bool, bool]] = []

    def update(*, home: Path, host_home: Path, allow_provision: bool, as_json: bool) -> int:
        calls.append((home, host_home, allow_provision, as_json))
        return 7

    args = _args(permissions_cmd="update-helper", runtime=command_runtime, json=as_json)
    assert cmd.run(args, update=update) == 7
    assert calls == [(command_runtime.home, command_runtime.host_home, True, as_json)]
