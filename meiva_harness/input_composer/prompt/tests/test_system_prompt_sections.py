"""The sections Meiva Harness writes about its own tools and loop all render."""

from base.agents.prompt.skill_selection import SkillView
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home
from meiva_harness.input_composer.prompt._inputs import LiveSdk, SectionInputs
from meiva_harness.input_composer.prompt.system_prompt import (
    FRAMEWORK_SECTIONS,
    FrameworkSection,
)
from meiva_harness.lm.providers.registry import build_model_catalog


def _slices(*, llm_model: str = "deepseek-flash", **changes: object) -> AgentSlices:
    return fixture_slices({"llm_model": llm_model}, default_reader=defaults(**changes))


def _inputs(*, llm_model: str = "deepseek-flash", **changes: object) -> SectionInputs:
    live = LiveSdk(SkillView(("*",), (), (), ()), ())
    return SectionInputs(
        _slices(llm_model=llm_model, **changes),
        build_model_catalog(home=meiva_home()),
        live,
    )


def test_every_registered_section_renders_from_the_same_inputs() -> None:
    sections: tuple[FrameworkSection, ...] = FRAMEWORK_SECTIONS
    inputs = _inputs()

    rendered = [section.build(inputs) for section in sections]

    assert all(isinstance(text, str) for text in rendered)
    assert len(rendered) == len(sections)
    assert any(text for text in rendered)


def test_code_mode_guidance_can_be_disabled() -> None:
    heading = "# Code Mode — batch work into fewer calls"
    default = _inputs()
    disabled = _inputs(agent__prompt_code_mode_enabled=False)

    assert any(heading in section.build(default) for section in FRAMEWORK_SECTIONS)
    assert all(heading not in section.build(disabled) for section in FRAMEWORK_SECTIONS)
