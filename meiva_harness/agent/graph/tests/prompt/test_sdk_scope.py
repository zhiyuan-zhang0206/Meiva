# meiva:note
# The expansion plan: which SDK paths the system prompt expands, decided from values.
from __future__ import annotations

from base.agents.prompt.sdk_scope import (
    disabled_by_sdk_config,
    expand_plan,
)


def test_members_of_a_capability_surface_are_refused_and_reported() -> None:
    plan = expand_plan(
        ["skills", "skills.gmail", "files", "mcps.chrome", "skills.gmail"],
        discovered=(),
    )

    assert plan.paths == ("skills", "files")
    assert plan.refused == ("skills.gmail", "mcps.chrome")


def test_a_disable_entry_covers_the_path_and_everything_below_it() -> None:
    disabled = ("watcher", "self.compact")

    assert disabled_by_sdk_config("watcher", disabled)
    assert disabled_by_sdk_config("watcher.launch", disabled)
    assert disabled_by_sdk_config("self.compact", disabled)
    assert not disabled_by_sdk_config("self", disabled)
    assert not disabled_by_sdk_config("watchers", disabled)
