"""The facts of one harness that decide how a prompt is written for it."""

from pathlib import Path

import pytest

from base.agents.prompt.profile import display_path
from base.api_contracts.runtime.agent.agent_contract import Harness

_HOME = Path("/home/someone")


@pytest.mark.parametrize(
    ("harness", "shown"),
    [
        (Harness.MEIVA, "~/notes/MEMORY.md"),
        (Harness.CLAUDE_CODE, "~/notes/MEMORY.md"),
        (Harness.CODEX, "~/notes/MEMORY.md"),
        (Harness.ANTIGRAVITY, "/home/someone/notes/MEMORY.md"),
    ],
)
def test_a_path_is_shown_as_the_file_tool_of_the_harness_takes_it(
    harness: Harness, shown: str
) -> None:
    assert display_path(_HOME / "notes/MEMORY.md", home=_HOME, harness=harness) == shown
    outside = Path("/srv/notes/MEMORY.md")
    assert display_path(outside, home=_HOME, harness=harness) == str(outside)
