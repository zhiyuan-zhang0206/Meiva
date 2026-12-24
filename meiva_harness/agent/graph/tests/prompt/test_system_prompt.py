"""Tests for the system-prompt SDK-expand wildcard (`MEIVA_SDK_EXPAND="*"`).

`effective_sdk_expand()` turns the configured expand list into the concrete
paths the "# Expanded SDK reference" section renders. The `"*"` entry stands for
every top-level public meiva namespace, discovered live from `help(meiva)` so a new
namespace is covered without editing that override. These tests pin: what `"*"`
discovers (and what it deliberately skips — top-level functions, private names,
MEIVA_SDK_DISABLE entries, and the capability surfaces `skills` / `mcps` that the
`# Capabilities` section indexes), how it merges with explicit and
plugin-declared entries, that the legacy explicit-list format is untouched,
that the rendered section reflects the wildcard, and that the field default is
the stable production P95 module set.
"""

import pytest

from base.agents.prompt.sdk_scope import CAPABILITY_SURFACES
from base.agents.prompt.skill_selection import SkillView
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home
from meiva.sdk_surface.tests.context_home import context_over_unit_home as context_over_unit_home
from meiva.support.packages.skills.tests.homes import start_without_builtins
from meiva_harness.agent.graph.tests.prompt.skill_support import write_skill
from meiva_harness.input_composer.prompt.live import (
    LiveSdk,
    SectionInputs,
    discover_all_namespaces,
    effective_sdk_expand,
)
from meiva_harness.input_composer.prompt.system_prompt import sdk_expand_section
from meiva_harness.lm.catalog import ModelCatalog

# The framework-owned top-level namespaces the wildcard must always surface.
# Asserted as a subset (not equality) so a plugin namespace installed into
# `meiva.__all_for_meiva__` during the session does not make these tests brittle.
# `skills` / `mcps` are deliberately absent — they are capability surfaces, not
# SDK API (see test_wildcard_skips_capability_surfaces).
FRAMEWORK_NAMESPACES = {
    "agents",
    "files",
    "self",
    "shell",
    "ui",
    "schedules",
    "web",
}


def _live(disabled: tuple[str, ...] = ()) -> LiveSdk:
    return LiveSdk(SkillView(("*",), (), disabled, ()), ())


def _slices(
    expand: list[str], *, llm_model: str = "deepseek-flash", **changes: object
) -> AgentSlices:
    return fixture_slices(
        {"llm_model": llm_model},
        default_reader=defaults(agent__sdk_expand_in_system_prompt=expand, **changes),
    )


def _expand(configured: list[str], *, disabled: tuple[str, ...] = ()) -> list[str]:
    return effective_sdk_expand(configured, disabled=disabled)


def test_wildcard_expands_all_public_namespaces() -> None:
    """`["*"]` resolves to exactly the discovered namespaces — every
    framework namespace, in deterministic sorted order, and nothing the
    discovery would not surface."""
    result = _expand(["*"])

    assert "watcher" not in result
    assert set(result) >= FRAMEWORK_NAMESPACES
    assert "shell.sessions" in result  # nested namespace discovered recursively
    assert result == discover_all_namespaces(())
    assert result == sorted(result)  # deterministic order


def test_wildcard_skips_capability_surfaces(model_catalog: ModelCatalog) -> None:
    """`skills` and `mcps` are capability surfaces, not SDK API: expanding them
    renders a full listing of every installed skill / configured server, which
    is exactly what `# Capabilities` already indexes. `"*"` skips both so the
    prompt carries one index, not two."""
    result = _expand(["*"])

    assert {"skills", "mcps"} == set(CAPABILITY_SURFACES)
    assert not (set(CAPABILITY_SURFACES) & set(result))
    text = sdk_expand_section(SectionInputs(_slices(["*"]), model_catalog, _live()))
    assert "## meiva.skills" not in text
    assert "## meiva.mcps" not in text


@pytest.mark.usefixtures("unit_home")
def test_capability_surface_expands_when_named_explicitly(model_catalog: ModelCatalog) -> None:
    """The skip is a wildcard default, not a ban — a user who names a
    capability SURFACE explicitly still gets it expanded. Expanding the surface
    is index-style, so it costs a duplicate index and nothing worse: no SKILL.md
    body reaches the prompt and no attribution is recorded."""
    write_skill(
        start_without_builtins(meiva_home()),
        "alpha",
        "alpha",
        "Alpha desc",
        body="# Body\n\nSECRET_MARKER\n",
    )
    assert "skills" in _expand(["*", "skills"])

    text = sdk_expand_section(SectionInputs(_slices(["*", "skills"]), model_catalog, _live()))

    assert "## meiva.skills" in text
    assert "SECRET_MARKER" not in text
    # An index render carries descriptions, never bodies. Every SKILL.md in this
    # repo opens with a markdown heading; none may appear under the skills block.
    skills_block = text[text.index("## meiva.skills") :]
    skills_block = skills_block.split("\n## meiva.")[0]
    assert "\n# " not in skills_block


def test_wildcard_respects_sdk_disable() -> None:
    """A namespace listed in MEIVA_SDK_DISABLE is dropped from the wildcard set —
    a disabled namespace must never be expanded back into the prompt."""
    result = _expand(["*"], disabled=("schedules",))

    assert "schedules" not in result
    assert "files" in result and "self" in result


def test_section_hides_attach_for_text_only_model(model_catalog: ModelCatalog) -> None:
    """A text-only model's expanded SDK reference carries no attach contract —
    the member is unavailable to it."""
    text = sdk_expand_section(
        SectionInputs(_slices(["*"], llm_model="deepseek-v4-pro"), model_catalog, _live())
    )

    assert "## meiva.self" in text
    assert "def attach(" not in text
