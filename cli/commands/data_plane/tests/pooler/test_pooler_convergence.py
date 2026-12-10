# meiva:note
# What bringing the pooler up does for each state it can be found in: a plan over values, with
# no pooler and no clock.

from __future__ import annotations

import itertools

from cli.commands.data_plane.pooler.convergence import (
    AnnounceChangedRestart,
    AnnounceDegradedRestart,
    AwaitReachableBind,
    BindContext,
    Launch,
    PoolerObservation,
    Reload,
    StopRunning,
    WriteFiles,
    plan_convergence,
)

_FRESH_START = AwaitReachableBind(BindContext.FRESH_START)


# meiva:note
# A pooler that is not running is born only after the reachable address is assigned: one born
# earlier degrades to loopback-only while a loopback probe reads it as healthy.
def test_a_pooler_that_is_not_running_waits_for_the_address_and_starts() -> None:
    plan = plan_convergence(
        PoolerObservation(running=False, restart_required=True, public_listener=False)
    )

    assert plan == (WriteFiles(), _FRESH_START, Launch())


# meiva:note
# A running pooler whose files are unchanged and whose public listener verifies is reloaded and
# never waited on: a blip on the private network must not hold `meiva start` hostage behind a
# serving pooler.
def test_a_healthy_unchanged_pooler_is_reloaded_without_waiting() -> None:
    plan = plan_convergence(
        PoolerObservation(running=True, restart_required=False, public_listener=True)
    )

    assert plan == (WriteFiles(), Reload())


# meiva:note
# A changed userlist or ini restarts a healthy pooler: a reload keeps a removed user that
# already authenticated.
def test_restart_only_changes_replace_a_healthy_pooler_before_writing() -> None:
    plan = plan_convergence(
        PoolerObservation(running=True, restart_required=True, public_listener=True)
    )

    assert plan == (_FRESH_START, AnnounceChangedRestart(), StopRunning(), WriteFiles(), Launch())


# meiva:note
# A pooler missing its public listener is restarted, because a reload does not retry a bind
# that failed at startup. The restart waits for the address before it stops the pooler it
# replaces, so a pooler that cannot be reborn healthy is left serving.
def test_a_degraded_pooler_is_restarted_after_the_address_is_there() -> None:
    plan = plan_convergence(
        PoolerObservation(running=True, restart_required=False, public_listener=False)
    )

    assert plan == (
        AwaitReachableBind(BindContext.RESTART_OF_DEGRADED),
        AnnounceDegradedRestart(),
        StopRunning(),
        WriteFiles(),
        Launch(),
    )


def test_a_degraded_pooler_restarts_whether_or_not_its_files_changed() -> None:
    unchanged = PoolerObservation(running=True, restart_required=False, public_listener=False)
    changed = PoolerObservation(running=True, restart_required=True, public_listener=False)

    assert plan_convergence(unchanged) == plan_convergence(changed)


# meiva:note
# A restart preserves the old files until the old process quits.
def test_every_plan_writes_before_reload_or_launch_and_after_stop() -> None:
    for running, changed, public in itertools.product((False, True), repeat=3):
        plan = plan_convergence(PoolerObservation(running, changed, public))

        assert plan.index(WriteFiles()) < len(plan) - 1
        if StopRunning() in plan:
            assert plan.index(StopRunning()) < plan.index(WriteFiles())
        assert plan[-1] in (Reload(), Launch())
        assert (StopRunning() in plan) == (running and not (public and not changed))
