# meiva:note
# Reading the cluster's roster through the hosts themselves: when a re-read is owed while
# heartbeats catch up, what an unlisted laptop may be, the name a host reports versus the ssh
# alias it was reached by, and every shape of reply that is not a roster.
# meiva:link cli/docs/fleet-update-window/fleet-update-window.md

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from base.paths.tests.fake_scratch import FakeScratch
from cli.fleet_update.choices import parse
from cli.fleet_update.fleet_verify import roster
from cli.fleet_update.plan.host_failures import PARTIAL_FAILURE_EXIT
from cli.fleet_update.session import FailedError, Pacing, Session
from cli.tests.fleet_update.fleet_update_cluster import Cluster


def test_the_roster_is_re_read_while_heartbeats_catch_up(
    env: tuple[Cluster, Callable[..., int]],
) -> None:
    cluster, run = env
    assert run("down") == 0
    cluster.roster_lag = 3
    assert run("up") == 0
    assert cluster.roster_reads == 4


def test_a_roster_that_never_agrees_fails_with_its_last_state(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    assert run("down") == 0
    cluster.roster_lag = 10**6
    cluster.pacing = Pacing(roster_poll_s=0.25)
    assert run("up", "--roster-timeout", "1") == 3
    assert cluster.roster_reads >= 1
    out = capsys.readouterr().out
    assert "roster after 1s: offline ['gw', 'mac', 'lin']" in out
    # meiva:note
    # A roster that never agrees leaves every host unverified, and every host still gets a line
    # saying why: skipping the refresh as well would hide the one stage that still ran.
    assert "refresh" in {k for k, _ in cluster.effects}
    assert (
        len(
            [
                line
                for line in out.splitlines()
                if line.startswith("matrix:") and "failed at 'roster'" in line
            ]
        )
        == 3
    )


_LAPTOP_OFF = {"row": (False, False, None, None, True)}


def test_an_unlisted_offline_machine_is_reported_not_required(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    assert run("down") == 0
    cluster.laptop = _LAPTOP_OFF
    assert run("up") == 0
    out = capsys.readouterr().out
    assert "roster: laptop is not listed, not checked: online=False head=None running=None" in out
    refreshes = [a for k, a in cluster.effects if k == "refresh"]
    assert len(refreshes) == 3 and set(refreshes) == {"gw", "mac", "lin"}
    assert "up complete: every listed machine runs" in out


def test_a_listed_machine_that_is_offline_fails(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    assert run("down") == 0
    cluster.laptop = _LAPTOP_OFF
    cluster.silent.add("lin")
    cluster.pacing = Pacing(roster_poll_s=0.25)
    assert run("up", "--roster-timeout", "1") == 3
    out = capsys.readouterr().out
    assert "roster after 1s: offline ['lin']" in out
    assert (
        len(
            [
                line
                for line in out.splitlines()
                if line.startswith("matrix:") and "failed at 'roster'" in line
            ]
        )
        == 3
    )


def test_the_roster_name_comes_from_the_host_not_its_ssh_alias(
    env: tuple[Cluster, Callable[..., int]],
) -> None:
    cluster, run = env
    assert run("down") == 0
    cluster.names["mac"] = "mac-mini"
    assert run("up") == 0
    assert cluster.roster_reads == 1
    assert any(a == "mac" and "ConfiguredMachineIdentity" in c for a, c in cluster.commands)


@pytest.mark.parametrize("reply", ["Traceback (most recent call last):", "", '{"name": "gw"}'])
def test_a_roster_reply_that_is_no_roster_fails_every_host_at_the_roster_without_a_traceback(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str], reply: str
) -> None:
    cluster, run = env
    assert run("down") == 0
    cluster.roster_reply = reply
    assert run("up") == PARTIAL_FAILURE_EXIT
    out = capsys.readouterr().out
    assert out.count("failed at 'roster': the roster ") == 3 + 3
    assert "Traceback" not in out.replace(reply, "")
    assert "refresh" in {k for k, _ in cluster.effects}


def test_a_listed_host_with_no_roster_row_is_an_error(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    assert run("down") == 0
    cluster.hidden.add("lin")
    assert run("up") == 3
    out = capsys.readouterr().out
    assert "no roster row for ['lin']" in out
    assert (
        len(
            [
                line
                for line in out.splitlines()
                if line.startswith("matrix:") and "failed at 'roster'" in line
            ]
        )
        == 3
    )


_UNSETTLED_ROSTER = json.dumps(
    [
        {
            "name": "mac-mini",
            "online": True,
            "identity_mismatch": False,
            "head_sha": "a" * 40,
            "running_sha": "b" * 40,
            "serve_agent_runner": True,
        }
    ]
)


class _Timers:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _Gateway:
    def __init__(self, reply: str, pacing: Pacing, timers: _Timers, *, most_reads: int) -> None:
        self.reply = reply
        self.pacing = pacing
        self.timers = timers
        self.most_reads = most_reads
        self.reads = 0
        self.said: list[str] = []

    def run(
        self, alias: str, command: str, *, effect: bool = True, stdin: str | None = None
    ) -> str:
        self.reads += 1
        if self.reads > self.most_reads:
            raise AssertionError("the roster wait never bounded its polls")
        return self.reply

    def say(self, line: str) -> None:
        self.said.append(line)


def test_the_roster_wait_is_spent_on_the_sessions_clock(tmp_path: Path) -> None:
    timers = _Timers()
    session = cast(
        Session,
        _Gateway(_UNSETTLED_ROSTER, Pacing(roster_poll_s=0.5), timers, most_reads=5),
    )
    args = parse(
        [
            "up",
            "--gateway",
            "gw",
            "--no-runners",
            "--log-dir",
            "logs",
            "--execute",
            "--all-services",
            "--start-timeout",
            "60",
            "--roster-timeout",
            "2",
        ],
        {},
        python=sys.executable,
        scratch=FakeScratch(tmp_path / "scratch"),
    )
    with pytest.raises(FailedError):
        _ = roster(session, args, {"mac": "mac-mini"}, "stdin", expect_offline=frozenset())

    assert timers.sleeps == [0.5, 0.5, 0.5, 0.5]
    assert timers.now == 2.0


def test_roster_agreement_on_old_sha_cannot_certify_a_run(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    cluster.roster_reply = json.dumps(
        [
            {
                "name": name,
                "online": True,
                "identity_mismatch": False,
                "head_sha": cluster.old,
                "running_sha": cluster.old,
                "serve_agent_runner": alias != "gw",
            }
            for alias, name in cluster.names.items()
        ]
    )

    assert run("run") == PARTIAL_FAILURE_EXIT
    assert f"roster is serving {cluster.old}, expected target {cluster.new}" in (
        capsys.readouterr().out
    )
