"""Pure contract tests for the process-lifecycle owner table and plans."""

from __future__ import annotations

import pytest

from base.host.env.process_lifecycle import (
    EXTERNAL_HARNESSES,
    PROCESS_LIFECYCLES,
    WORKLOAD_NICE,
    Group,
    Lifecycle,
    ProcessKind,
    SidecarKind,
    SpawnPlan,
    StopTarget,
    UnitPolicy,
    lifecycle_for,
    spawn_plan,
    stop_plan,
    unit_lifecycle,
)
from base.host.env.processes import AGENT_AUTH_ENV


def _all_lifecycles() -> list[tuple[tuple[ProcessKind, str | None], Lifecycle]]:
    return list(PROCESS_LIFECYCLES.items())


def _all_plans() -> list[tuple[ProcessKind, str | None, SpawnPlan]]:
    plans: list[tuple[ProcessKind, str | None, SpawnPlan]] = []
    for (kind, variant), _lifecycle in _all_lifecycles():
        if kind is ProcessKind.EXTERNAL_CLI or kind in (ProcessKind.EXTERNAL_PROBE,):
            plans.append((kind, variant, spawn_plan(kind, harness=variant)))
        elif kind is ProcessKind.SIDECAR:
            plans.append((kind, variant, spawn_plan(kind, sidecar=SidecarKind(variant))))
        else:
            plans.append((kind, variant, spawn_plan(kind)))
    return plans


def test_the_lifecycle_table_covers_every_kind_and_variant_once() -> None:
    expected: set[tuple[ProcessKind, str | None]] = set()
    for kind in ProcessKind:
        if kind in (
            ProcessKind.EXTERNAL_CLI,
            ProcessKind.EXTERNAL_PROBE,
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


def test_turn_children_stay_in_the_launchd_group() -> None:
    assert lifecycle_for(ProcessKind.MEIVA_HARNESS).group is Group.INHERIT
    assert lifecycle_for(ProcessKind.EXTERNAL_CLI, harness="codex").group is Group.INHERIT
    assert lifecycle_for(ProcessKind.EXTERNAL_CLI, harness="claude_code").group is Group.SDK_OWNED
    assert lifecycle_for(ProcessKind.EXTERNAL_CLI, harness="antigravity").group is Group.OWN_SESSION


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
    interactive = {**service, "ProcessType": "Interactive"}
    assert unit_lifecycle(ProcessKind.HOST) == interactive
    assert unit_lifecycle(ProcessKind.WEB) == interactive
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
    }
    for kind in (
        set(ProcessKind)
        - unit_policies
        - {
            ProcessKind.EXTERNAL_CLI,
            ProcessKind.EXTERNAL_PROBE,
        }
    ):
        with pytest.raises(ValueError, match="not a launchd unit"):
            _ = unit_lifecycle(
                kind, sidecar=SidecarKind.BROWSER if kind is ProcessKind.SIDECAR else None
            )
    with pytest.raises(ValueError, match="requires an external harness"):
        _ = unit_lifecycle(ProcessKind.EXTERNAL_CLI)


def test_nice_policy_covers_only_agent_workload_kinds() -> None:
    assert WORKLOAD_NICE == 10
    workload_keys: set[tuple[ProcessKind, str | None]] = {
        (ProcessKind.AGENT_SHELL, None),
        (ProcessKind.MEIVA_HARNESS, None),
        (ProcessKind.EXEC_CHILD, None),
        (ProcessKind.SCHEDULE, None),
        (ProcessKind.SCHEDULE_JOB, None),
        (ProcessKind.SHELL_COMMAND, None),
        *((ProcessKind.EXTERNAL_CLI, harness) for harness in EXTERNAL_HARNESSES),
    }
    for kind, variant, plan in _all_plans():
        if (kind, variant) in workload_keys:
            assert plan.nice == WORKLOAD_NICE, (kind, variant)
        else:
            assert plan.nice is None, (kind, variant)
    for bad in (-1, 20, True, 10.0, "10"):
        with pytest.raises(ValueError, match="nice must be None or an integer"):
            _ = Lifecycle(
                group=Group.OWN_SESSION,
                stop=lifecycle_for(ProcessKind.TOOL).stop,
                nice=bad,  # type: ignore[arg-type]
            )
