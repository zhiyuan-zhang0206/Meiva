# meiva:note
# The strict decision modules under `meiva/sdk_surface/pure`, as tables over values.


from __future__ import annotations

import pytest

from meiva.sdk_surface.pure.caller.identity_plan import (
    CallerFacts,
    self_action_refusal,
)
from meiva.sdk_surface.pure.plans.load_plan import (
    IdentityFacts,
    LaunchFacts,
    LoadFacts,
    LoadPlan,
    LoadStep,
    MissingNameFacts,
    MissingNameStep,
    launched_process,
    plan_load,
    plan_missing_name,
)
from meiva.support.context.tests.agents import agent_uuid


def _caller(
    agent_id: int | None = 7,
    *,
    owns_loop: bool = True,
    harness: str = "meiva",
) -> CallerFacts:
    return CallerFacts(
        agent_id=None if agent_id is None else agent_uuid(agent_id),
        owns_loop=owns_loop,
        harness=harness,
    )


def test_self_actions_need_a_loop_owner_with_an_agent_id() -> None:
    assert self_action_refusal(_caller(1), "compact") is None
    assert "background script" in (
        self_action_refusal(_caller(1, owns_loop=False), "compact") or ""
    )
    assert "established agent identity" in (self_action_refusal(_caller(None), "terminate") or "")
    assert "established agent identity" in (self_action_refusal(None, "terminate") or "")


def test_an_external_harness_self_action_refusal_uses_the_adapter_kind() -> None:
    assert "read tools" in (self_action_refusal(_caller(1, harness="claude_code"), "attach") or "")
    compact = self_action_refusal(_caller(1, harness="claude_code"), "compact")
    assert compact is not None
    assert "/compact" in compact
    assert "compact()" in compact


# meiva:note
# --- what an SDK-load request does ---


def _load(**changes: bool) -> LoadFacts:
    facts = {
        "installed": False,
        "attempted": False,
        "failed": False,
        "config_supplied": False,
        "context_bound": False,
        "launched": False,
    }
    return LoadFacts(**{**facts, **changes})


@pytest.mark.parametrize(
    ("facts", "plan"),
    [
        (_load(failed=True, attempted=True, installed=True), LoadPlan(LoadStep.RAISE_FAILURE)),
        (_load(installed=True), LoadPlan(LoadStep.BIND_CATALOG)),
        (_load(attempted=True), LoadPlan(LoadStep.NOTHING)),
        (_load(), LoadPlan(LoadStep.LOAD_SURFACE)),
        (_load(launched=True), LoadPlan(LoadStep.LOAD_SURFACE, prepare_launched=True)),
        (_load(launched=True, config_supplied=True), LoadPlan(LoadStep.LOAD_SURFACE)),
        (_load(launched=True, context_bound=True), LoadPlan(LoadStep.LOAD_SURFACE)),
    ],
)
def test_the_load_step_follows_the_slot_and_the_request(facts: LoadFacts, plan: LoadPlan) -> None:
    assert plan_load(facts) == plan


@pytest.mark.parametrize(
    ("facts", "launched"),
    [
        (LaunchFacts(True, IdentityFacts(True, False), False), True),
        (LaunchFacts(True, IdentityFacts(False, False, True), False), True),
        (LaunchFacts(True, IdentityFacts(True, True), True), False),
        (LaunchFacts(True, IdentityFacts(False, False), True), False),
        (LaunchFacts(True, None, True), False),
        (LaunchFacts(False, None, True), True),
        (LaunchFacts(False, None, False, True), True),
        (LaunchFacts(False, None, False), False),
    ],
)
def test_a_process_is_launched_by_its_bound_identity_or_else_by_the_environment(
    facts: LaunchFacts, launched: bool
) -> None:
    assert launched_process(facts) is launched


# meiva:note
# The suppressed diagnostics are deliberate here: the code under test is handed the argument
# shapes the type checker rejects.
def _missing(**changes: bool | None) -> MissingNameFacts:
    facts: dict[str, bool | None] = {
        "private": False,
        "entry_complete": True,
        "failed": False,
        "installed": False,
        "attempted": False,
        "launched_child": None,
    }
    return MissingNameFacts(**{**facts, **changes})  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize(
    ("facts", "step"),
    [
        (_missing(private=True), MissingNameStep.IGNORE),
        (_missing(entry_complete=False), MissingNameStep.IGNORE),
        (_missing(failed=True), MissingNameStep.RAISE_FAILURE),
        (_missing(installed=True), MissingNameStep.IGNORE),
        (_missing(attempted=True), MissingNameStep.IGNORE),
        (_missing(), MissingNameStep.ASK_LAUNCHED),
        (_missing(launched_child=False), MissingNameStep.IGNORE),
        (_missing(launched_child=True), MissingNameStep.LOAD),
        (_missing(launched_child=True, installed=True), MissingNameStep.LOADED),
    ],
)
def test_a_missing_public_name_loads_plugins_only_for_a_launched_child(
    facts: MissingNameFacts, step: MissingNameStep
) -> None:
    assert plan_missing_name(facts) is step
