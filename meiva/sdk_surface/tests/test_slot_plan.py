# meiva:note
# `meiva/sdk_surface/context/installation/plans/slot_plan.py` and `attempt_plan.py` unit tests: what
# the installation slot of the `meiva` module becomes after a skill root
# mounted or unmounted and a load attempt, and what a failed load left
# in it. Asserted by value on `Installation` values; nothing here touches the module. The slot
# writers are covered by the install and skill-source tests.

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from meiva.sdk_surface.context.installation.plans.attempt_plan import (
    attempt_marked,
    load_failure,
)
from meiva.sdk_surface.context.installation.plans.slot_plan import (
    SlotWrite,
    mounted,
    unmounted,
)
from meiva.sdk_surface.context.installation.state import (
    Installation,
    Loading,
    SDKDisabled,
    SkillProvider,
)


def _provider(name: str) -> SkillProvider:
    root = Path(name)
    return lambda: [root]


def _installation() -> Installation:
    return Installation.bare()


def test_a_recorded_failure_is_what_a_failed_load_leaves() -> None:
    failure = RuntimeError("surface install failed")
    assert load_failure(Loading(None, failure)) is failure


def test_anything_beyond_mounted_skill_roots_keeps_an_installation_when_the_last_provider_goes() -> (
    None
):
    mine = _provider("a")
    mounted_value = mounted(None, mine)
    base = Installation.bare_provider_mount(mine)

    def read_project_context(_path: Path) -> None:
        return None

    for extra in (
        replace(base, read_project_context=read_project_context),
        replace(base, counted=((object(), "read"),)),
        replace(base, disabled=frozenset({"monitor"})),
        replace(base, undo=(SDKDisabled(lambda: None),)),
    ):
        write = unmounted(None, mounted_value, extra, mine)
        assert write is not None
        assert isinstance(write.value, Installation), extra
        assert write.value.skill_providers == ()


def test_unmounting_an_untouched_slot_puts_the_prior_value_back() -> None:
    provider = _provider("a")
    prior = _installation()
    mounted_value = mounted(prior, provider)
    assert unmounted(prior, mounted_value, mounted_value, provider) == SlotWrite(prior)
    assert unmounted(None, mounted_value, mounted_value, provider) == SlotWrite(None)


def test_unmounting_from_an_installation_replaced_since_drops_only_this_provider() -> None:
    mine, other = _provider("a"), _provider("b")
    mounted_value = mounted(None, mine)
    replaced = replace(_installation(), skill_providers=(other, mine))
    write = unmounted(None, mounted_value, replaced, mine)
    assert write is not None
    assert isinstance(write.value, Installation)
    assert write.value.skill_providers == (other,)


def test_marking_an_attempt_wraps_the_installation_the_slot_holds() -> None:
    installation = _installation()
    write = attempt_marked(installation)
    assert write is not None
    assert isinstance(write.value, Loading)
    assert write.value.installation is installation
