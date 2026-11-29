# meiva:note
# The checks a window refuses on, and the ones it reports instead: the stored-schedule and
# drift verifications, the preflight refusals, the stop journal a host writes, and the fact
# that no half reads a hold.
# meiva:link cli/docs/fleet-update-window/fleet-update-window.md

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypedDict, cast

import pytest

from base.db import connect_url
from base.db.code_version_gate import read_minimum_code_version
from base.deploy.schema.migrations import MIGRATION_LOCK_KEY, schema_mutation_lock
from base.host.env.agent_env import AGENT_ID_ENV
from base.native_process.code_version import first_parent_count
from base.paths import repo_root
from cli.fleet_update.plan.host_commands import CLEAN
from cli.fleet_update.plan.host_failures import PARTIAL_FAILURE_EXIT
from cli.fleet_update.plan.release_target import (
    ReleaseCertificate,
    format_tag_message,
)
from cli.fleet_update.probes.schema import guard_stop
from cli.tests.fleet_update.fleet_update_cluster import (
    Cluster,
    certify_commit,
    git,
    run_host_shell,
)


def test_drift_checks_run_after_the_refresh(
    env: tuple[Cluster, Callable[..., int]],
) -> None:
    cluster, run = env
    assert run("down") == 0
    assert run("up") == 0
    assert [a for k, a in cluster.effects if k == "schedules-verify"] == ["gw"]
    plugins = [a for k, a in cluster.effects if k == "plugins-verify"]
    assert len(plugins) == 3 and set(plugins) == {"gw", "mac", "lin"}
    kinds = [kind for kind, _ in cluster.effects]
    first_verify = min(
        i for i, k in enumerate(kinds) if k in ("schedules-verify", "plugins-verify")
    )
    assert first_verify > max(i for i, k in enumerate(kinds) if k == "refresh")


@pytest.mark.parametrize(
    ("failing", "detail"),
    [
        (("schedules-verify", "gw"), "RED the schedules-verify detail from gw"),
        (("plugins-verify", "mac"), "RED the plugins-verify detail from mac"),
        (("sessions-verify", "mac"), "RED the sessions-verify detail from mac"),
    ],
)
def test_a_red_drift_check_fails_up_with_its_detail(
    env: tuple[Cluster, Callable[..., int]],
    capsys: pytest.CaptureFixture[str],
    failing: tuple[str, str],
    detail: str,
) -> None:
    cluster, run = env
    assert run("down") == 0
    cluster.fail[failing] = 1
    assert run("up") == 3
    out = capsys.readouterr().out
    assert detail in out and f"matrix: {failing[1]} failed at" in out
    assert "refresh" in {k for k, _ in cluster.effects}
    plugins = [a for k, a in cluster.effects if k == "plugins-verify"]
    assert len(plugins) == 3 and set(plugins) == {"gw", "mac", "lin"}
    sessions = [a for k, a in cluster.effects if k == "sessions-verify"]
    assert set(sessions) == {"gw", "mac", "lin"}, "every host's session records are checked"


def test_every_red_drift_check_is_reported_not_only_the_first(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    assert run("down") == 0
    cluster.fail[("schedules-verify", "gw")] = 1
    cluster.fail[("plugins-verify", "lin")] = 1
    assert run("up") == 3
    lines = capsys.readouterr().out.splitlines()
    failed = [line for line in lines if "matrix:" in line and "failed at" in line]
    assert any("gw" in line and "schedules verify" in line for line in failed)
    assert any("lin" in line and "plugins verify" in line for line in failed)


_RED_ROW = (
    "RED id=12 name=hierarchy-worker missing=call-signature:L42 catch_up(): "
    "missing a required argument: 'triggers'"
)


def test_stored_schedules_are_checked_against_new_before_anything_stops(
    env: tuple[Cluster, Callable[..., int]],
) -> None:
    cluster, run = env
    assert run("down") == 0
    kinds = [kind for kind, _ in cluster.effects]
    assert kinds.count("pre-verify") == 1
    assert kinds.index("pre-verify") < kinds.index("stop")


@pytest.mark.parametrize("command", ["run", "down"])
def test_a_red_stored_schedule_warns_and_continues_before_any_stop(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str], command: str
) -> None:
    cluster, run = env
    cluster.stored_schedules = (1, ["RESULT ts=t checked=13 green=12 red=1 rc=1", _RED_ROW])
    assert run(command) == 0
    out = capsys.readouterr().out
    assert "WARNING: stored schedule scripts red" in out and _RED_ROW in out
    assert "stop" in {k for k, _ in cluster.effects}


def test_allow_red_schedules_proceeds_and_still_lists_the_rows(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    cluster.stored_schedules = (1, [_RED_ROW])
    assert run("down", "--allow-red-schedules") == 0
    out = capsys.readouterr().out
    assert "WARNING: stored schedule scripts red" in out and _RED_ROW in out
    stops = [a for k, a in cluster.effects if k == "stop"]
    assert set(stops[:-1]) == {"mac", "lin"} and stops[-1] == "gw"


def test_a_check_that_could_not_run_warns_and_continues(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    cluster.stored_schedules = (2, ["TOOL-ERROR OperationalError: connection refused"])
    assert run("down") == 0
    out = capsys.readouterr().out
    assert "WARNING: stored schedule scripts unevaluable" in out and "connection refused" in out
    assert "stop" in {k for k, _ in cluster.effects}


def test_a_verdict_reused_from_the_earlier_pass_is_said_and_the_down_goes_on(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    note = "REUSED: the stored schedules cannot be read now; using the verdict recorded earlier"
    cluster.stored_schedules = (0, [note])
    assert run("down") == 0
    assert note in capsys.readouterr().out
    assert "stop" in {kind for kind, _ in cluster.effects}


def test_the_dry_run_reports_that_it_skipped_schedule_verification(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    cluster.stored_schedules = (1, [_RED_ROW])
    assert run("down", "--dry-run") == 0
    assert "stored-schedule verify: skipped" in capsys.readouterr().out
    assert cluster.effects == []


def test_packages_refresh_reports_and_never_forces(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    _, run = env
    assert run("down") == 0
    assert run("up") == 0
    out = capsys.readouterr().out
    assert out.count("packages refresh [") == 3
    assert "packages refresh [mac] summary: applied 2, conflict 1" in out


def test_a_dirty_tree_is_shown_not_cleaned(tmp_path: Path) -> None:
    repo = tmp_path / "dirty"
    repo.mkdir()
    git(repo, "init", "-q", "--initial-branch=main")

    def check() -> subprocess.CompletedProcess[str]:
        return run_host_shell(["bash", "-c", CLEAN], cwd=repo)

    assert check().returncode == 0
    for n in range(25):
        (repo / f"stray-{n:02}.txt").write_text("x")
    dirty = check()
    assert dirty.returncode == 1
    assert dirty.stdout.count("?? stray-") == 20 and "?? stray-00.txt" in dirty.stdout
    assert "move them away (do not delete)" in dirty.stdout
    assert len(list(repo.glob("stray-*.txt"))) == 25


_UNSAFE: list[tuple[str, object]] = [("hook", "yes"), ("active", "yes"), ("dirty", 3)]


@pytest.mark.parametrize(("key", "value"), _UNSAFE)
def test_preflight_refuses(
    env: tuple[Cluster, Callable[..., int]], key: str, value: object
) -> None:
    cluster, run = env
    cluster.hosts["gw"][key] = value
    assert run("down") == 2
    assert cluster.effects == []


@pytest.mark.parametrize(("key", "value"), _UNSAFE)
def test_an_unsafe_runner_refuses_before_the_stop_wave(
    env: tuple[Cluster, Callable[..., int]],
    capsys: pytest.CaptureFixture[str],
    key: str,
    value: object,
) -> None:
    cluster, run = env
    cluster.hosts["lin"][key] = value
    assert run("down") == 2
    assert cluster.effects == []
    assert "refused: lin:" in capsys.readouterr().out
    assert all(host["up"] and host["head"] == cluster.old for host in cluster.hosts.values())


@pytest.mark.parametrize("command", ["run", "down", "up"])
def test_refuses_inside_an_meiva_agent(
    env: tuple[Cluster, Callable[..., int]], command: str
) -> None:
    cluster, run = env
    cluster.environ[AGENT_ID_ENV] = "7"
    assert run(command) == 2
    assert cluster.effects == []


def test_hosts_that_disagree_on_head_are_refused(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    cluster.hosts["lin"]["head"] = "deadbeefdeadbeef"
    assert run("down") == 2
    assert cluster.effects == []
    assert "hosts disagree on HEAD" in capsys.readouterr().out


def test_a_python_change_needs_the_flag(env: tuple[Cluster, Callable[..., int]]) -> None:
    cluster, run = env
    repo = cluster.repo
    (repo / ".python-version").write_text("3.12.13\n")
    git(repo, "commit", "-qam", "python")
    cluster.new = git(repo, "rev-parse", "HEAD")
    certify_commit(repo, cluster.new, version="v2026.10.24.120001")
    assert run("down") == 2 and cluster.effects == []
    assert run("down", "--allow-python-change") == 0


@pytest.mark.parametrize(
    "journal",
    [
        {"operation": "stop", "complete": False},
        {"operation": "stop", "complete": True, "result": {"rc": 1}},
        {"operation": "restart", "complete": True, "result": {"rc": 0}},
        None,
    ],
)
def test_down_judges_a_stop_by_the_hosts_journal_as_well_as_the_exit_code(
    env: tuple[Cluster, Callable[..., int]],
    capsys: pytest.CaptureFixture[str],
    journal: dict[str, Any] | None,
) -> None:
    cluster, run = env
    cluster.journal_after_stop["lin"] = journal

    assert run("down") == PARTIAL_FAILURE_EXIT

    out = capsys.readouterr().out
    assert "DEFERRED: lin left out at 'stop'" in out
    assert "stop exited 0 but its journal records no completed stop" in out
    assert {alias for kind, alias in cluster.effects if kind == "switch"} == {"gw", "mac"}


def test_down_and_up_never_read_a_hold(env: tuple[Cluster, Callable[..., int]]) -> None:
    cluster, run = env

    assert run("down") == 0
    assert run("up") == 0

    assert any("lifecycle-op.json" in command for _alias, command in cluster.commands)
    assert not any("status --json" in command for _alias, command in cluster.commands)


def test_up_judges_a_start_by_its_exit_code(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    assert run("down") == 0
    cluster.fail[("start", "lin")] = 1

    assert run("up") == PARTIAL_FAILURE_EXIT

    assert "PARTIAL: lin failed" in capsys.readouterr().out
    assert all(cluster.hosts[alias]["up"] for alias in ("gw", "mac"))


@pytest.mark.parametrize("channel", ["stable", "latest"])
def test_channel_mode_switches_hosts_to_the_certified_channel_commit(
    env: tuple[Cluster, Callable[..., int]],
    capsys: pytest.CaptureFixture[str],
    channel: str,
) -> None:
    cluster, run = env
    assert run("down", "--channel", channel) == 0
    out = capsys.readouterr().out
    assert f"target: channel {channel} -> v2026.10.24.120000 @ {cluster.new[:12]}" in out
    assert all(h["head"] == cluster.new for h in cluster.hosts.values())


def test_release_mode_supports_exact_certified_rollback_and_hotfix_tags(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    repo = cluster.repo
    (repo / "uv.lock").write_text("hotfix-1\n")
    git(repo, "commit", "-qam", "hotfix-1")
    hotfix_sha = git(repo, "rev-parse", "HEAD")
    cluster.new = hotfix_sha
    certify_commit(
        repo,
        hotfix_sha,
        version="v2026.10.24.120000-hf1",
        channels=("latest",),
        hotfix_of="v2026.10.24.120000",
    )

    assert run("down") == 0
    out = capsys.readouterr().out
    assert f"target: channel latest -> v2026.10.24.120000-hf1 @ {hotfix_sha[:12]}" in out
    assert all(h["head"] == hotfix_sha for h in cluster.hosts.values())


def test_uncertified_or_tampered_targets_refuse_exit_2_before_any_ssh_command(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    repo = cluster.repo
    unreleased_head = git(repo, "rev-parse", "HEAD")

    git(repo, "tag", "-f", "channel/latest", unreleased_head)
    assert run("down", "--channel", "latest") == 2
    assert "channel/latest is not an annotated channel tag" in capsys.readouterr().out
    assert cluster.commands == [] and cluster.effects == []

    git(repo, "tag", "-f", "-a", "channel/latest", "-m", "manual pointer", unreleased_head)
    assert run("down", "--channel", "latest") == 2
    assert "lacks a valid meiva-channel/v1 JSON pointer" in capsys.readouterr().out
    assert cluster.commands == [] and cluster.effects == []

    forged_cert = ReleaseCertificate(
        version="v2026.10.24.130002",
        sha=cluster.new,
        source_ref="refs/heads/main",
        gate_run_id="99",
        gate_run_url="https://github.com/example/Meiva/actions/runs/99",
        certified_at="2026-10-24T13:00:02Z",
    )
    git(
        repo,
        "tag",
        "-a",
        "v2026.10.24.130002",
        "-m",
        format_tag_message(forged_cert),
        unreleased_head,
    )
    from cli.fleet_update.plan.release_target import ChannelPointer

    dangling_ptr = ChannelPointer(
        channel="latest",
        version="v2026.10.24.130002",
        sha=unreleased_head,
        updated_at="2026-10-24T13:00:02Z",
    )
    git(
        repo,
        "tag",
        "-f",
        "-a",
        "channel/latest",
        "-m",
        format_tag_message(dangling_ptr),
        unreleased_head,
    )
    assert run("down", "--channel", "latest") == 2
    out = capsys.readouterr().out
    assert "not peeled commit" in out, out
    assert cluster.commands == [] and cluster.effects == []


def test_track_branch_rolls_out_unreleased_origin_branch_with_explicit_notice(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    repo = cluster.repo
    (repo / "uv.lock").write_text("preview-1\n")
    git(repo, "commit", "-qam", "preview-1")
    (repo / "uv.lock").write_text("preview-2\n")
    git(repo, "commit", "-qam", "preview-2")
    tip_preview = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/feat/preview", tip_preview)

    assert run("down", "--track-branch", "feat/missing") == 2
    assert "origin/feat/missing is not present" in capsys.readouterr().out
    assert cluster.commands == []

    cluster.new = tip_preview
    assert run("down", "--track-branch", "feat/preview") == 0
    out = capsys.readouterr().out
    assert (
        f"target: UNRELEASED branch feat/preview @ {tip_preview} (preview / rapid-iteration mode)"
        in out
    )
    assert all(h["head"] == tip_preview for h in cluster.hosts.values())


def test_down_refuses_when_floor_rises_after_prepare(
    env: tuple[Cluster, Callable[..., int]],
    db_url: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cluster, run = env
    target = cluster.new
    version = first_parent_count(cluster.repo, target)
    with connect_url(db_url, autocommit=True) as conn:
        floor = read_minimum_code_version(conn)
    minimum = max(version, floor) + 1
    cluster.environ.update(
        {
            "FLEET_STOP_GUARD_CASE": json.dumps(
                {
                    "db_url": db_url,
                    "floor": floor,
                    "minimum": minimum,
                    "version": version,
                    "target": target,
                }
            ),
            "PYTHONPATH": str(repo_root()),
        }
    )
    try:
        assert run("down") == 2
        assert (
            f"target version {version} is below database minimum {minimum}"
            in capsys.readouterr().out
        )
        assert not any(kind in {"stop", "switch", "silence-open"} for kind, _ in cluster.effects)
        assert all(cluster.host_up.values())
        assert any(
            "-m cli.fleet_update.probes prepare " in command for _, command in cluster.commands
        )
    finally:
        with connect_url(db_url, autocommit=True) as conn:
            _ = conn.execute(
                "UPDATE deployment_state SET min_code_version = %s WHERE id = 1", (floor,)
            )


def test_stop_admission_and_schema_mutation_share_one_postgres_lock(db_url: str) -> None:
    with connect_url(db_url, autocommit=True) as applier:
        floor = read_minimum_code_version(applier)

        def expect_applier_blocked(minimum: Callable[[], int]) -> None:
            assert minimum() == floor
            row = applier.execute(
                "SELECT pg_try_advisory_lock(%s)", (MIGRATION_LOCK_KEY,)
            ).fetchone()
            assert row == (False,)

        guard_stop(db_url, version=floor, hold=expect_applier_blocked)
        with (
            schema_mutation_lock(applier),
            pytest.raises(RuntimeError, match="schema mutation already holds stop admission"),
        ):
            guard_stop(db_url, version=floor, hold=expect_applier_blocked)


def test_down_recovers_runners_if_stop_admission_closes_before_gateway(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    cluster.fail["stop-guard-after-runners", "gw"] = 1
    assert run("down") == 1
    assert {(kind, alias) for kind, alias in cluster.effects if kind == "stop"} == {
        ("stop", "lin"),
        ("stop", "mac"),
    }
    assert all(cluster.host_up.values())
    assert not any(kind == "switch" for kind, _ in cluster.effects)
    assert "stop admission connection closed" in capsys.readouterr().out


class _StopGuardCase(TypedDict):
    db_url: str
    floor: int
    minimum: int
    version: int
    target: str


def _run_stop_guard_case(case: _StopGuardCase) -> int:
    with connect_url(case["db_url"], autocommit=True) as conn:
        _ = conn.execute(
            "UPDATE deployment_state SET min_code_version = %s WHERE id = 1 AND min_code_version = %s",
            (case["minimum"], case["floor"]),
        )

    def hold(minimum: Callable[[], int]) -> None:
        _ = minimum()
        print(f"FLEET_STOP_GUARD={case['target']}", flush=True)

    try:
        guard_stop(case["db_url"], version=case["version"], hold=hold)
    except RuntimeError as exc:
        print(exc, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(
        _run_stop_guard_case(
            cast("_StopGuardCase", json.loads(os.environ["FLEET_STOP_GUARD_CASE"]))
        )
    )
