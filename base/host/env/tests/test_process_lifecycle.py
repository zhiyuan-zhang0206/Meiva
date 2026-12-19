"""Pure contract tests for the process-lifecycle owner table and plans."""

from __future__ import annotations

import signal

import pytest

from base.host.env.process_lifecycle import (
    DEPLOY_DETACHED_TIMEOUT_S,
    DEPLOY_GIT_TIMEOUT_S,
    DEPLOY_PREFLIGHT_TIMEOUT_S,
    DEPLOY_TIMEOUTS,
    DEPLOY_UV_PNPM_TIMEOUT_S,
    EXTERNAL_HARNESSES,
    PROCESS_LIFECYCLES,
    DeployOperation,
    DurableRecord,
    FdLimit,
    Group,
    HostDeath,
    Lifecycle,
    ProcessKind,
    SidecarKind,
    SpawnPlan,
    StopReason,
    StopRequest,
    StopSpec,
    StopTarget,
    UnitPolicy,
    deploy_timeout_s,
    fd_limit,
    lifecycle_for,
    spawn_plan,
    stop_plan,
    unit_lifecycle,
)
from base.host.env.processes import AGENT_AUTH_ENV, PROCESS_RECIPES
from base.native_process.os_platform import DAEMON_FD_LIMIT


def _all_lifecycles() -> list[tuple[tuple[ProcessKind, str | None], Lifecycle]]:
    return list(PROCESS_LIFECYCLES.items())


def _all_plans() -> list[tuple[ProcessKind, str | None, SpawnPlan]]:
    plans: list[tuple[ProcessKind, str | None, SpawnPlan]] = []
    for (kind, variant), _lifecycle in _all_lifecycles():
        if kind is ProcessKind.EXTERNAL_CLI or kind in (
            ProcessKind.EXTERNAL_PROBE,
            ProcessKind.SCHEDULE_JOB,
        ):
            plans.append((kind, variant, spawn_plan(kind, harness=variant)))
        elif kind is ProcessKind.SIDECAR:
            plans.append((kind, variant, spawn_plan(kind, sidecar=SidecarKind(variant))))
        else:
            plans.append((kind, variant, spawn_plan(kind)))
    return plans


def test_the_closed_kind_set_has_no_fork_and_one_recipe_each() -> None:
    assert set(PROCESS_RECIPES) == set(ProcessKind)
    assert not any("fork" in kind.value for kind in ProcessKind)
    assert ProcessKind.EXTERNAL_CLI in _all_plans_kinds()
    assert ProcessKind.TOOL in _all_plans_kinds()
    assert ProcessKind.DEPLOY_DETACHED in _all_plans_kinds()
    assert ProcessKind.CHROME in _all_plans_kinds()
    assert ProcessKind.BROWSER_COMPANION in _all_plans_kinds()
    assert ProcessKind.SSH_TUNNEL in _all_plans_kinds()
    assert ProcessKind.HELPER_CHILD in _all_plans_kinds()
    assert ProcessKind.MCP_CHILD in _all_plans_kinds()
    assert ProcessKind.SCHEDULE_JOB in _all_plans_kinds()


def _all_plans_kinds() -> set[ProcessKind]:
    return {kind for kind, _variant in PROCESS_LIFECYCLES}


def test_the_lifecycle_table_covers_every_kind_and_variant_once() -> None:
    expected: set[tuple[ProcessKind, str | None]] = set()
    for kind in ProcessKind:
        if kind in (
            ProcessKind.EXTERNAL_CLI,
            ProcessKind.EXTERNAL_PROBE,
            ProcessKind.SCHEDULE_JOB,
        ):
            expected.update((kind, harness) for harness in EXTERNAL_HARNESSES)
        elif kind is ProcessKind.SIDECAR:
            expected.update((kind, sidecar.value) for sidecar in SidecarKind)
        else:
            expected.add((kind, None))
    assert set(PROCESS_LIFECYCLES) == expected
    assert set(EXTERNAL_HARNESSES) == set(AGENT_AUTH_ENV)
    for (kind, variant), lifecycle in _all_lifecycles():
        assert isinstance(lifecycle, Lifecycle), (kind, variant)
        assert not (
            lifecycle.group in (Group.INHERIT, Group.UNIT_GROUP)
            and lifecycle.stop.target is StopTarget.GROUP
        ), (kind, variant)


def test_spawn_plan_only_starts_a_session_for_own_session_kinds() -> None:
    for kind, variant, plan in _all_plans():
        is_own = plan.group is Group.OWN_SESSION
        assert plan.start_new_session is is_own, (kind, variant)


def test_own_session_kinds_and_host_turn_children() -> None:
    own = {(kind, variant) for kind, variant, plan in _all_plans() if plan.start_new_session}
    assert (ProcessKind.EXEC_CHILD, None) in own
    assert (ProcessKind.SCHEDULE, None) in own
    assert (ProcessKind.CHROME, None) in own
    assert (ProcessKind.DEPLOY_DETACHED, None) in own
    assert (ProcessKind.HELPER_CHILD, None) in own
    assert (ProcessKind.EXTERNAL_CLI, "antigravity") in own
    assert (ProcessKind.MEIVA_HARNESS, None) not in own
    assert (ProcessKind.EXTERNAL_CLI, "codex") not in own
    assert (ProcessKind.EXTERNAL_CLI, "claude_code") not in own
    assert (ProcessKind.TOOL, None) not in own
    assert (ProcessKind.SCHEDULE_JOB, "claude_code") not in own


def test_host_death_for_turn_children_stays_in_the_launchd_group() -> None:
    harness = lifecycle_for(ProcessKind.MEIVA_HARNESS)
    codex = lifecycle_for(ProcessKind.EXTERNAL_CLI, harness="codex")
    claude = lifecycle_for(ProcessKind.EXTERNAL_CLI, harness="claude_code")
    for lifecycle in (harness, codex, claude):
        assert lifecycle.host_death is HostDeath.UNIT_GROUP
        assert lifecycle.durable_record is DurableRecord.NONE
    assert harness.group is Group.INHERIT
    assert codex.group is Group.INHERIT
    assert claude.group is Group.SDK_OWNED


def test_only_antigravity_keeps_a_plain_per_agent_process_record() -> None:
    agy = lifecycle_for(ProcessKind.EXTERNAL_CLI, harness="antigravity")
    assert agy.group is Group.OWN_SESSION
    assert agy.host_death is HostDeath.REAP_AT_NEXT_START
    assert agy.durable_record is DurableRecord.PER_AGENT_PROCESS_ROW
    per_agent = {
        (kind, variant)
        for (kind, variant), lifecycle in _all_lifecycles()
        if lifecycle.durable_record is DurableRecord.PER_AGENT_PROCESS_ROW
    }
    assert per_agent == {(ProcessKind.EXTERNAL_CLI, "antigravity")}
    assert "writer_fence" not in {record.value for record in DurableRecord}


def test_exec_stop_plans_use_grace_and_cancel_signal() -> None:
    stop_exec = stop_plan(ProcessKind.EXEC_CHILD)
    cancel_exec = stop_plan(ProcessKind.EXEC_CHILD, StopReason.CANCEL)
    timeout_exec = stop_plan(ProcessKind.EXEC_CHILD, StopReason.TIMEOUT)
    assert stop_exec.signal == signal.SIGTERM
    assert cancel_exec.signal == signal.SIGINT
    assert timeout_exec.signal == signal.SIGTERM
    assert stop_exec.grace_s == 2.0
    assert stop_exec.kill_signal == signal.SIGKILL
    assert stop_exec.target is StopTarget.GROUP


def test_schedule_stop_plan_has_zero_grace_and_kills_the_group() -> None:
    schedule = stop_plan(ProcessKind.SCHEDULE)
    assert schedule.signal == signal.SIGKILL
    assert schedule.grace_s == 0.0
    assert schedule.target is StopTarget.GROUP


def test_pty_and_sidecar_stop_plans_keep_their_grace_values() -> None:
    shell = stop_plan(ProcessKind.AGENT_SHELL)
    assert shell.request is StopRequest.PTY_CLOSE
    assert shell.grace_s == 5.0
    assert shell.kill_wait_s == 3.0
    companion = stop_plan(ProcessKind.BROWSER_COMPANION)
    assert companion.grace_s == 20.0
    assert companion.target is StopTarget.PID


def test_probe_and_tool_stop_plans_are_one_shot_tree_targets() -> None:
    probe = stop_plan(ProcessKind.EXTERNAL_PROBE, harness="codex")
    assert probe.grace_s == 2.0
    assert probe.target is StopTarget.GROUP
    tool = stop_plan(ProcessKind.TOOL)
    assert tool.target is StopTarget.OBSERVED_TREE
    assert tool.grace_s == 3.0
    with pytest.raises(ValueError, match="unknown stop reason"):
        _ = stop_plan(ProcessKind.TOOL, "bogus")


def test_stop_spec_and_lifecycle_validation_fail_fast() -> None:
    with pytest.raises(ValueError, match="grace_s"):
        _ = StopSpec(grace_s=-1.0)
    with pytest.raises(ValueError, match="signal"):
        _ = StopSpec(signal=0)
    with pytest.raises(ValueError, match="share a parent/unit group"):
        _ = Lifecycle(
            restart_owner=lifecycle_for(ProcessKind.TOOL).restart_owner,
            group=Group.INHERIT,
            stop=StopSpec(target=StopTarget.GROUP),
            host_death=HostDeath.PARENT_GROUP,
        )
    with pytest.raises(ValueError, match="REAP_AT_NEXT_START"):
        _ = Lifecycle(
            restart_owner=lifecycle_for(ProcessKind.SCHEDULE).restart_owner,
            group=Group.OWN_SESSION,
            stop=StopSpec(target=StopTarget.GROUP),
            host_death=HostDeath.REAP_AT_NEXT_START,
        )


def test_unknown_kind_harness_sidecar_and_reason_fail_fast() -> None:
    with pytest.raises(ValueError, match="unknown process kind"):
        _ = spawn_plan("not-a-kind")
    with pytest.raises(ValueError, match="requires an external harness"):
        _ = spawn_plan(ProcessKind.EXTERNAL_CLI)
    with pytest.raises(ValueError, match="unknown external harness"):
        _ = spawn_plan(ProcessKind.EXTERNAL_CLI, harness="bogus")
    with pytest.raises(ValueError, match="known sidecar"):
        _ = spawn_plan(ProcessKind.SIDECAR, sidecar="bogus")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="harness applies only"):
        _ = spawn_plan(ProcessKind.TOOL, harness="codex")
    with pytest.raises(ValueError, match="sidecar applies only"):
        _ = spawn_plan(ProcessKind.TOOL, sidecar=SidecarKind.BROWSER)
    with pytest.raises(ValueError, match="unknown stop reason"):
        _ = stop_plan(ProcessKind.TOOL, "unknown")


def test_unit_lifecycle_yields_canonical_plist_values() -> None:
    service = {"KeepAlive": True, "RunAtLoad": True, "ThrottleInterval": 5, "ExitTimeOut": 30}
    assert unit_lifecycle(ProcessKind.HOST) == service
    assert unit_lifecycle(ProcessKind.WEB) == service
    assert unit_lifecycle(ProcessKind.EXTERNAL_BRIDGE) == service
    for sidecar in SidecarKind:
        assert unit_lifecycle(ProcessKind.SIDECAR, sidecar=sidecar) == service
    assert unit_lifecycle(ProcessKind.DEPLOY) == {"KeepAlive": False, "RunAtLoad": True}
    assert unit_lifecycle(ProcessKind.PERMISSIONS_HELPER) == {
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
    }
    unit_policies = {
        kind
        for kind, _variant, plan in _all_plans()
        if plan.lifecycle.unit_policy is not UnitPolicy.NONE
    }
    assert unit_policies == {
        ProcessKind.HOST,
        ProcessKind.DEPLOY,
        ProcessKind.WEB,
        ProcessKind.SIDECAR,
        ProcessKind.PERMISSIONS_HELPER,
        ProcessKind.EXTERNAL_BRIDGE,
    }
    for kind in (
        set(ProcessKind)
        - unit_policies
        - {
            ProcessKind.EXTERNAL_CLI,
            ProcessKind.EXTERNAL_PROBE,
            ProcessKind.SCHEDULE_JOB,
        }
    ):
        with pytest.raises(ValueError, match="not a launchd unit"):
            _ = unit_lifecycle(
                kind, sidecar=SidecarKind.BROWSER if kind is ProcessKind.SIDECAR else None
            )
    with pytest.raises(ValueError, match="requires an external harness"):
        _ = unit_lifecycle(ProcessKind.EXTERNAL_CLI)


def test_fd_limit_is_raised_only_for_host_and_pty_sessions() -> None:
    assert DAEMON_FD_LIMIT == 10240
    assert fd_limit(ProcessKind.HOST) is FdLimit.DAEMON_FD_LIMIT
    assert (
        fd_limit(ProcessKind.SIDECAR, sidecar=SidecarKind.PTY_SESSIONS) is FdLimit.DAEMON_FD_LIMIT
    )
    for kind, variant, plan in _all_plans():
        should_raise = (kind is ProcessKind.HOST) or (
            kind is ProcessKind.SIDECAR and variant == SidecarKind.PTY_SESSIONS.value
        )
        assert (plan.fd_limit is FdLimit.DAEMON_FD_LIMIT) is should_raise, (kind, variant)
    assert fd_limit(ProcessKind.SIDECAR, sidecar=SidecarKind.BROWSER) is FdLimit.INHERIT
    assert fd_limit(ProcessKind.TOOL) is FdLimit.INHERIT


def test_deploy_timeouts_are_owner_constants_and_fail_fast_for_unknown_operations() -> None:
    assert DEPLOY_PREFLIGHT_TIMEOUT_S == 60.0
    assert DEPLOY_GIT_TIMEOUT_S == 300.0
    assert DEPLOY_UV_PNPM_TIMEOUT_S == 1800.0
    assert DEPLOY_DETACHED_TIMEOUT_S == 3600.0
    assert DEPLOY_TIMEOUTS[DeployOperation.PREFLIGHT] == 60.0
    assert DEPLOY_TIMEOUTS[DeployOperation.GIT] == 300.0
    assert DEPLOY_TIMEOUTS[DeployOperation.UV_PNPM] == 1800.0
    assert DEPLOY_TIMEOUTS[DeployOperation.DETACHED] == 3600.0
    assert deploy_timeout_s("preflight") == 60.0
    assert deploy_timeout_s("detached") == 3600.0
    assert lifecycle_for(ProcessKind.DEPLOY_DETACHED).timeout.value == "deploy_detached"
    with pytest.raises(ValueError, match="unknown deploy operation"):
        _ = deploy_timeout_s("bogus")
