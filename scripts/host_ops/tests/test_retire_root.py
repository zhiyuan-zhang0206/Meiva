# meiva:note
# The host-side stop and re-seed are driven against a fake helper client. The controller is driven
# against a scripted host connection; the probe script runs for real against a fake launchctl so its
# `pgrep` pattern and fact lines are exercised, not described.
from __future__ import annotations

import json
import os
import shlex
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast

import pytest

from base.host.permissions_helper.wire import RootSeedConfig, RootStatus
from scripts.host_ops.host_deploy import retire_root
from scripts.host_ops.host_deploy.fleet_config import FleetHostTarget
from scripts.host_ops.host_deploy.retire_root import (
    blockers,
    load_seed,
    reseed_root_once,
    rollback_target,
    run_target,
    stop_root_once,
)

_SEED: RootSeedConfig = {
    "argv": ["/src/.venv/bin/python3", "-m", "legacy.root"],
    "cwd": "/src",
    "run_dir": "/h/run/meiva-root",
    "stdout": "/h/run/meiva-root/out.log",
    "stderr": "/h/run/meiva-root/err.log",
    "env": {"SECRET_TOKEN": "do-not-print"},
}


def _status(state: str, *, stop: bool = False) -> RootStatus:
    return {"state": state, "seeded": state != "unseeded", "restarts": 0, "stop_requested": stop}


class _Helper:
    """A helper whose root keeper moves between states the way the Swift keeper does."""

    def __init__(self, state: str, *, stop: bool = False, stuck: bool = False) -> None:
        self.current = _status(state, stop=stop)
        self.stuck = stuck
        self.calls: list[str] = []

    def root_status(self) -> RootStatus:
        return dict(self.current)  # pyright: ignore[reportReturnType]

    def stop_root(self) -> RootStatus:
        self.calls.append("stop")
        if not self.stuck:
            self.current = _status("stopped", stop=True)
        return self.root_status()

    def seed_root(self, config: RootSeedConfig) -> RootStatus:
        assert config == _SEED
        self.calls.append("seed")
        self.current = _status("running")
        return self.root_status()


def _clock() -> tuple[Callable[[float], None], Callable[[], float]]:
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    return sleep, lambda: now[0]


@pytest.mark.parametrize(
    ("state", "stop", "outcome", "calls"),
    [
        ("running", False, "stopped", ["stop"]),
        ("backoff", False, "stopped", ["stop"]),
        ("exited", False, "stopped", ["stop"]),
        ("stopped", False, "stopped", ["stop"]),  # stopped without a durable intent
        ("stopped", True, "already-stopped", []),
        ("unseeded", False, "no-root", []),
    ],
)
def test_stop_is_durable_and_a_second_run_changes_nothing(
    state: str, stop: bool, outcome: str, calls: list[str]
) -> None:
    helper = _Helper(state, stop=stop)
    sleep, now = _clock()
    result = stop_root_once(helper, wait_s=5, sleep=sleep, monotonic=now)
    assert result["outcome"] == outcome and helper.calls == calls
    again = stop_root_once(helper, wait_s=5, sleep=sleep, monotonic=now)
    assert again["outcome"] in {"already-stopped", "no-root"} and helper.calls == calls
    assert "seed" not in cast("dict[str, object]", result["status"])


def test_a_foreign_root_is_never_stopped() -> None:
    helper = _Helper("conflict")
    sleep, now = _clock()
    with pytest.raises(RuntimeError, match="foreign or lost"):
        _ = stop_root_once(helper, wait_s=5, sleep=sleep, monotonic=now)
    assert helper.calls == []


def test_a_root_that_does_not_stop_in_time_is_an_error() -> None:
    helper = _Helper("running", stuck=True)
    sleep, now = _clock()
    with pytest.raises(RuntimeError, match="did not stop"):
        _ = stop_root_once(helper, wait_s=3, sleep=sleep, monotonic=now)


def test_reseed_clears_a_stop_and_is_a_no_op_while_running() -> None:
    helper = _Helper("stopped", stop=True)
    sleep, now = _clock()
    assert reseed_root_once(helper, _SEED, wait_s=5, sleep=sleep, monotonic=now)["outcome"] == (
        "reseeded"
    )
    assert reseed_root_once(helper, _SEED, wait_s=5, sleep=sleep, monotonic=now)["outcome"] == (
        "already-running"
    )
    assert helper.calls == ["seed"]


def test_the_seed_file_is_checked_at_the_boundary() -> None:
    assert load_seed(json.dumps(_SEED).encode()) == _SEED
    with pytest.raises(ValueError, match="unknown keys"):
        _ = load_seed(json.dumps({**_SEED, "extra": 1}).encode())
    with pytest.raises(ValueError, match="lacks keys"):
        _ = load_seed(json.dumps({"argv": []}).encode())
    with pytest.raises(ValueError, match="not a JSON object"):
        _ = load_seed(b"[]")


_READY = {
    "seed_file": "1",
    "pty": "1",
    "tailscale": "1",
    "keeper": "1",
    "now": "1000",
    "keeper_checked_at": "990.5",
    "tunnel_config": "1",
    "cloudflared_label": "1",
}


@pytest.mark.parametrize(
    ("change", "mentions"),
    [
        ({}, None),
        ({"seed_file": "0"}, "seed"),
        ({"pty": "0"}, "pty-sessions"),
        ({"keeper": "0"}, "tailscale-keeper"),
        ({"keeper_checked_at": "100"}, "tailscale-keeper"),  # a stale keeper is not a replacement
        ({"keeper_checked_at": ""}, "tailscale-keeper"),
        ({"tailscale": "0", "keeper": "0", "keeper_checked_at": ""}, None),
        ({"cloudflared_label": "0"}, "tunnel"),
        ({"cloudflared_label": "0", "tunnel_config": "0"}, None),  # no tunnel on this host
        ({"cloudflared_label": "0", "tunnel_config": "0", "tunnel_running": "1"}, "tunnel"),
    ],
)
def test_the_root_is_not_stopped_while_a_duty_has_no_replacement(
    change: dict[str, str], mentions: str | None
) -> None:
    found = blockers({**_READY, **change}, accept_tunnel_gap=False)
    if mentions is None:
        assert found == []
    else:
        assert len(found) == 1 and mentions in found[0]


def test_the_tunnel_gap_can_be_accepted_explicitly() -> None:
    assert blockers({**_READY, "cloudflared_label": "0"}, accept_tunnel_gap=True) == []


def _target(tmp_path: Path) -> FleetHostTarget:
    return FleetHostTarget(
        name="mini",
        ssh_target=None,
        host_home=str(tmp_path / ".meiva" / "host"),
        python_bin="/opt/py/bin/python3",
        uv_bin="/opt/uv/bin/uv",
        node_bin="/opt/node/bin/node",
        pnpm_bin="/opt/pnpm/bin/pnpm",
        host_label="io.meiva.host.mini",
        web_label=None,
        node_name="mini",
    )


def _facts(**change: str) -> bytes:
    return "\n".join(
        f"{k}={v}" for k, v in {**_READY, "root_process": "0", **change}.items()
    ).encode()


class _ScriptedOps:
    """A host connection that answers each kind of script from a table and records the calls."""

    def __init__(
        self, *, status: Mapping[str, object], stop: Mapping[str, object], facts: list[bytes]
    ):
        self.status, self.stop, self.facts = status, stop, list(facts)
        self.calls: list[str] = []
        self.files: dict[str, bytes] = {}

    def sh(self, script: str, stdin: bytes = b"") -> tuple[int, bytes]:
        for action in ("status", "stop", "reseed"):
            if f"retire_root ctl {action}" in script:
                self.calls.append(action)
                reply = {
                    "status": self.status,
                    "stop": self.stop,
                    "reseed": {"outcome": "reseeded"},
                }
                return (1 if "error" in reply[action] else 0), json.dumps(reply[action]).encode()
        if script.startswith("set -eu\numask 077"):
            self.calls.append("backup")
            return 0, b""
        self.calls.append("probe")
        return 0, self.facts.pop(0)

    def read(self, path: str) -> bytes | None:
        return self.files.get(path)


def _run(ops: _ScriptedOps, tmp_path: Path, *, apply: bool, gap: bool = False) -> dict[str, object]:
    return run_target(
        ops,
        _target(tmp_path),
        apply=apply,
        rid="r1",
        legacy_home=tmp_path / ".meiva",
        accept_tunnel_gap=gap,
    )


def test_a_dry_run_changes_nothing_and_reports_the_plan(tmp_path: Path) -> None:
    ops = _ScriptedOps(status={"state": "running"}, stop={}, facts=[_facts()])
    row = _run(ops, tmp_path, apply=False)
    assert row["action"] == "stop" and "blocked" not in row and "apply" not in row
    assert ops.calls == ["status", "probe"]


def test_a_blocked_host_is_not_touched_even_with_apply(tmp_path: Path) -> None:
    ops = _ScriptedOps(status={"state": "running"}, stop={}, facts=[_facts(pty="0")])
    row = _run(ops, tmp_path, apply=True)
    assert row["blocked"] and "apply" not in row
    assert ops.calls == ["status", "probe"]


def test_a_host_with_no_root_or_a_standing_stop_is_a_no_op(tmp_path: Path) -> None:
    for status in ({"state": "unseeded"}, {"state": "stopped", "stop_requested": True}):
        ops = _ScriptedOps(status=status, stop={}, facts=[])
        assert _run(ops, tmp_path, apply=True)["action"] == "none"
        assert ops.calls == ["status"]


def test_apply_backs_up_the_seed_stops_the_root_and_verifies(tmp_path: Path) -> None:
    ops = _ScriptedOps(
        status={"state": "running"},
        stop={"outcome": "stopped"},
        facts=[_facts(), _facts()],
    )
    row = _run(ops, tmp_path, apply=True)
    assert row["apply"] == {
        "ok": True,
        "outcome": "stopped",
        "backup": f"{tmp_path}/.meiva/host/state/backups/retire-root-r1",
    }
    assert ops.calls == ["status", "probe", "backup", "stop", "probe"]


def test_a_failed_verification_re_seeds_the_root(tmp_path: Path) -> None:
    ops = _ScriptedOps(
        status={"state": "running"},
        stop={"outcome": "stopped"},
        facts=[_facts(), _facts(root_process="1", pty="0")],
    )
    applied = cast("dict[str, object]", _run(ops, tmp_path, apply=True)["apply"])
    assert applied["ok"] is False and applied["rolled_back"] == {"ok": True, "outcome": "reseeded"}
    assert ops.calls[-2:] == ["probe", "reseed"]


def test_a_failed_stop_re_seeds_the_root(tmp_path: Path) -> None:
    ops = _ScriptedOps(
        status={"state": "running"}, stop={"error": "boom"}, facts=[_facts(), _facts()]
    )
    applied = cast("dict[str, object]", _run(ops, tmp_path, apply=True)["apply"])
    assert applied["ok"] is False and "boom" in str(applied["detail"])
    assert ops.calls[-1] == "reseed"


def test_rollback_needs_the_backup_of_that_run(tmp_path: Path) -> None:
    target = _target(tmp_path)
    ops = _ScriptedOps(status={}, stop={}, facts=[])
    missing = rollback_target(ops, target, rid="r1", legacy_home=tmp_path / ".meiva", apply=True)
    assert missing["blocked"] and ops.calls == []
    ops.files[f"{retire_root.backup_dir(target, 'r1')}/seed.json"] = b"{}"
    done = rollback_target(ops, target, rid="r1", legacy_home=tmp_path / ".meiva", apply=True)
    assert done["apply"] == {"ok": True, "outcome": "reseeded"} and ops.calls == ["reseed"]


def test_the_probe_reads_launchd_files_and_finds_a_running_root(tmp_path: Path) -> None:
    home = Path(_target(tmp_path).host_home)
    (home / "run").mkdir(parents=True)
    _ = (home / "run" / "tailscale-state.json").write_text(
        json.dumps({"cli": True, "backend_state": "Running", "checked_at": 1234.5})
    )
    seed = tmp_path / "seed.json"
    _ = seed.write_text("{}")
    fake = tmp_path / "fakebin"
    fake.mkdir()
    # Only the pty and keeper jobs are loaded.
    _ = (fake / "launchctl").write_text(
        '#!/bin/sh\ncase "$2" in *pty-sessions|*tailscale-keeper) exit 0;; esac\nexit 1\n'
    )
    (fake / "launchctl").chmod(0o755)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}", "HOME": str(tmp_path)}
    # A process whose command line carries the root module name, as the real one does.
    root = subprocess.Popen(["sh", "-c", "sleep 30; :", "services.supervision.meiva_root"], env=env)
    try:
        target = _target(tmp_path)
        script = retire_root.PROBE_SH.format(
            home=target.host_home,
            pty_label="io.meiva.host.mini.sidecar.pty-sessions",
            keeper_label="io.meiva.host.mini.tailscale-keeper",
            cloudflared_label="io.meiva.host.mini.sidecar.cloudflared",
            root_pattern=shlex.quote(retire_root.ROOT_PROCESS_PATTERN),
            seed_file=str(seed),
        )
        done = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
        facts = retire_root.parse_facts(done.stdout)
    finally:
        root.kill()
        _ = root.wait()
    assert facts["pty"] == "1" and facts["keeper"] == "1" and facts["cloudflared_label"] == "0"
    assert facts["keeper_checked_at"] == "1234.5" and facts["seed_file"] == "1"
    assert facts["tunnel_config"] == "0" and facts["root_process"] == "1"
