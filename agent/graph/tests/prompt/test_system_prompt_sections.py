"""Gating logic for framework-owned system-prompt sections.

`invest_in_the_future_section` is gated by `prompt_invest_future_enabled`
(MEIVA_SYSTEM_PROMPT_INVEST_FUTURE). The section renders when it is on, is
suppressed when it is off, and defaults on through the per-model floor.

`communication_style_section` is the odd one out: it is selected, not gated —
'oriented' / 'concise' / 'silent' always render something — except for the
fourth member, 'off', which is a gate like any other and renders nothing.
"""

import os
import re
from collections.abc import Callable

import pytest

from agent.graph.prompt.live import LiveSdk, SectionInputs
from agent.graph.prompt.skill_selection import SkillView
from agent.graph.prompt.system_prompt import (
    FRAMEWORK_SECTIONS,
    HARNESS_FRAMEWORK_SECTIONS,
    INVEST_IN_THE_FUTURE_SECTION,
    agent_workspace_pointer,
    align_before_action_section,
    build_system_prompt,
    codeact_section,
    communication_style_section,
    cross_machine_delegation_section,
    invest_in_the_future_section,
    keep_it_simple_section,
    temporal_awareness_section,
    ui_delivery_section,
    user_tone_section,
)
from base.config.tests.configuration import defaults
from base.host.boundary.untyped import object_sequence
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog import ModelCatalog
from base.log.tests.log_records import LogRecords
from base.packages.plugin_providers import build_model_catalog
from base.packages.plugins.extensions import EMPTY, ExtensionRegistry, PluginContributions
from base.paths import meiva_home

ENVIRON = dict(os.environ)


def _slices(**changes: object) -> AgentSlices:
    return AgentSlices.resolve(default_reader=defaults(**changes))


def _inputs(**changes: object) -> SectionInputs:
    live = LiveSdk(SkillView(("*",), (), (), ()), (), ())
    return SectionInputs(_slices(**changes), build_model_catalog(home=meiva_home()), live)


@pytest.mark.parametrize(
    "sections",
    [FRAMEWORK_SECTIONS, HARNESS_FRAMEWORK_SECTIONS],
    ids=["framework", "harness"],
)
def test_every_registered_section_renders_from_the_same_inputs(
    sections: tuple[Callable[[SectionInputs], str], ...],
) -> None:
    inputs = _inputs()

    rendered = [section(inputs) for section in sections]

    assert all(isinstance(text, str) for text in rendered)
    assert len(rendered) == len(sections) >= 15
    assert any(text for text in rendered)


def test_alignment_preserves_authorized_work_and_optional_methods() -> None:

    rendered = align_before_action_section(_inputs(agent__prompt_align_before_action_enabled=True))

    assert "outcome, cost, autonomy, or authority" in rendered
    assert "choose routine methods within the authorized scope yourself" in rendered
    assert "does not require another approval of settled instructions" in rendered
    assert "stop and confirm" not in rendered


@pytest.mark.parametrize(
    ("enabled", "expect_section"),
    [
        (True, True),
        (False, False),
    ],
)
def test_invest_in_the_future_section_gating(enabled: bool, expect_section: bool):

    rendered = invest_in_the_future_section(_inputs(agent__prompt_invest_future_enabled=enabled))

    if expect_section:
        assert "# Invest in the future" in rendered
    else:
        assert rendered == ""


def test_invest_in_the_future_section_is_verbatim():
    """The user-approved future-signal guidance is intentionally byte-exact."""

    rendered = invest_in_the_future_section(_inputs(agent__prompt_invest_future_enabled=True))

    assert rendered == INVEST_IN_THE_FUTURE_SECTION


def test_invest_in_the_future_section_defaults_to_on():

    rendered = invest_in_the_future_section(_inputs(agent__prompt_invest_future_enabled=None))

    assert rendered == INVEST_IN_THE_FUTURE_SECTION


def test_invest_in_the_future_section_has_no_platform_words_or_numeric_thresholds():

    rendered = invest_in_the_future_section(_inputs(agent__prompt_invest_future_enabled=True))

    assert re.search(r"\d", rendered) is None
    assert all(
        word not in rendered for word in ["CI", "flake", "MEIVA_", "GitHub", "task_registry"]
    )
    assert "Beyond the task at hand" not in rendered


def test_invest_in_the_future_section_never_filters_out_a_signal():

    rendered = invest_in_the_future_section(_inputs(agent__prompt_invest_future_enabled=True))

    assert all(
        sentence not in rendered
        for sentence in [
            "take no action",
            "do not manufacture future work",
            "when there is no meaningful signal",
        ]
    )


def test_invest_in_the_future_section_in_full_prompt_when_on():

    prompt = build_system_prompt(
        EMPTY,
        _slices(agent__prompt_invest_future_enabled=True),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )

    assert "# Invest in the future" in prompt
    assert "Beyond the task at hand" not in prompt
    assert prompt.count("Choose the smallest action that closes the signal") == 1


def test_invest_in_the_future_section_absent_from_full_prompt_when_off():

    prompt = build_system_prompt(
        EMPTY,
        _slices(agent__prompt_invest_future_enabled=False),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )

    assert "# Invest in the future" not in prompt
    assert "Beyond the task at hand" not in prompt


@pytest.mark.parametrize(
    ("enabled", "expect_section"),
    [
        (True, True),
        (False, False),
    ],
)
def test_temporal_awareness_section_gating(enabled: bool, expect_section: bool):

    rendered = temporal_awareness_section(_inputs(agent__prompt_temporal_awareness_enabled=enabled))

    if expect_section:
        assert "Temporal awareness" in rendered
    else:
        assert rendered == ""


@pytest.mark.parametrize(
    ("enabled", "expect_section"),
    [
        (True, True),
        (False, False),
    ],
)
def test_keep_it_simple_section_gating(enabled: bool, expect_section: bool):

    rendered = keep_it_simple_section(_inputs(agent__prompt_keep_it_simple_enabled=enabled))

    if expect_section:
        assert "Keep It Simple" in rendered
    else:
        assert rendered == ""


def test_keep_it_simple_section_carries_meta_principle():

    rendered = keep_it_simple_section(_inputs(agent__prompt_keep_it_simple_enabled=True))

    assert "Keep It Simple" in rendered
    assert "looks cheaper" in rendered and "conceptually simpler" in rendered
    assert "favor the principle even when it is tedious" in rendered
    assert "this meta-principle decides" in rendered


# --- CodeAct batching (MEIVA_SYSTEM_PROMPT_CODEACT, on by default) ---


def test_codeact_section_defaults_to_on():
    """Unconfigured clusters receive batching guidance in the assembled prompt."""
    assert _slices().prompt.prompt_codeact_enabled is True
    assert "# CodeAct" in build_system_prompt(
        EMPTY,
        _slices(),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )


@pytest.mark.parametrize(
    ("enabled", "expect_section"),
    [
        (True, True),
        (False, False),
    ],
)
def test_codeact_section_gating(enabled: bool, expect_section: bool):

    rendered = codeact_section(_inputs(agent__prompt_codeact_enabled=enabled))

    if expect_section:
        assert "CodeAct" in rendered
    else:
        assert rendered == ""


def test_codeact_section_urges_batching():
    """When it renders, the section pushes the batching behavior by name:
    known operations together, branches folded into one script, and the
    absence of an intermediate result to inspect as the condition for batching."""

    rendered = codeact_section(_inputs(agent__prompt_codeact_enabled=True))

    assert "execute_code" in rendered
    assert "Read independent files together" in rendered
    assert "inspect an intermediate result" in rendered
    assert "if-else" in rendered
    assert "Split calls" not in rendered


def test_codeact_section_in_full_prompt_when_on():
    """End-to-end: with the toggle on, the section is part of the assembled
    system prompt."""

    prompt = build_system_prompt(
        EMPTY,
        _slices(agent__prompt_codeact_enabled=True),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )

    assert "CodeAct" in prompt


def test_codeact_section_absent_from_full_prompt_when_off():
    """End-to-end: with an explicit off override, the section is gone from
    the assembled prompt entirely."""

    prompt = build_system_prompt(
        EMPTY,
        _slices(agent__prompt_codeact_enabled=False),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )

    assert "CodeAct" not in prompt


def test_temporal_awareness_invokes_ai_capability_timescale():

    rendered = temporal_awareness_section(_inputs(agent__prompt_temporal_awareness_enabled=True))

    assert "meiva.skills.meiva_workflow.capability_timescale" in rendered
    assert "scheduling, estimating, or judging the feasibility" in rendered


@pytest.mark.parametrize(
    ("enabled", "expect_section"),
    [
        (True, True),
        (False, False),
    ],
)
def test_ui_delivery_section_gating(enabled: bool, expect_section: bool):

    rendered = ui_delivery_section(_inputs(agent__prompt_ui_delivery_enabled=enabled))

    if expect_section:
        assert "Deliver through the UI" in rendered
    else:
        assert rendered == ""


def test_ui_delivery_section_prefers_ui_over_file_paths():
    """The section states the semantic rule — present content through the UI,
    call out the anti-pattern by name (a Markdown file plus its path as the
    presentation channel) — and keeps files their role as persistence and
    handoff. It names NO concrete SDK entry points: the rule is the stable
    part, function signatures are not, so the section must stay example-free."""

    rendered = ui_delivery_section(_inputs(agent__prompt_ui_delivery_enabled=True))

    assert "through the UI" in rendered
    assert "telling the user its path" in rendered
    assert "persistence" in rendered and "other agents" in rendered
    assert "meiva.ui." not in rendered  # example-free: no SDK function names


# --- Communication style ---


@pytest.mark.parametrize("style", ["oriented", "concise", "silent"])
def test_communication_style_only_renders_optional_narration(style: str) -> None:
    """Reply routing has one unconditional owner, independent from narration."""

    rendered = communication_style_section(_inputs(agent__agent_communication_style=style))

    assert rendered.startswith("# ")
    assert "meiva.ui.ask for persistent questions" in rendered
    assert "Reply in ordinary assistant text" not in rendered


def test_oriented_style_keeps_the_user_oriented() -> None:
    """Explicit live pairing allows substantive checkpoints, not a tool log."""

    rendered = communication_style_section(_inputs(agent__agent_communication_style="oriented"))

    assert rendered.startswith("# Keeping the user oriented")
    assert "This agent is configured for live pairing" in rendered
    assert "meaningful findings and checkpoints" in rendered
    assert "why it matters and what remains unresolved" in rendered
    assert "self-contained and useful to the user" in rendered
    assert "alongside each action" not in rendered


def test_silent_style_asks_for_no_narration_and_a_closing_report() -> None:
    """Silent means quiet *while working* plus one standalone report at the end —
    not silence about the outcome. Blockers still interrupt immediately."""

    rendered = communication_style_section(_inputs(agent__agent_communication_style="silent"))

    assert "Work without narrating" in rendered
    assert "one complete report" in rendered
    assert "blocker" in rendered
    # The oriented guidance is gone, not merely appended to.
    assert "Keeping the user oriented" not in rendered
    assert "don't work in long silences" not in rendered


def test_concise_style_speaks_only_at_milestones() -> None:
    """Between milestones the agent works without commenting — and neither of
    the other two styles' guidance leaks in."""

    rendered = communication_style_section(_inputs(agent__agent_communication_style="concise"))

    assert "Speak at milestones" in rendered
    assert "Keeping the user oriented" not in rendered
    assert "Work without narrating" not in rendered


def test_every_narrating_style_renders_a_distinct_section() -> None:
    """The Literal members minus 'off' and the rendered-section keys are the
    same set, and no two styles produce the same text — a missing style would
    KeyError at render time rather than silently fall back."""
    from typing import get_args

    from agent.graph.prompt.conversation import COMMUNICATION_STYLE_SECTIONS
    from base.config.domains.agent.settings import AgentSettings

    annotation = AgentSettings.model_fields["agent_communication_style"].annotation
    # The field is None-sentinel'd (`Literal[...] | None` — unset resolves the
    # per-model default); unwrap the union to the Literal member set.
    literal = next(a for a in object_sequence(get_args(annotation)) if a is not type(None))
    members = set(get_args(literal))
    assert set(COMMUNICATION_STYLE_SECTIONS) == members - {"off"}
    assert len(set(COMMUNICATION_STYLE_SECTIONS.values())) == len(COMMUNICATION_STYLE_SECTIONS)


def test_off_style_omits_the_section_entirely() -> None:
    """Off omits optional narration while the core reply policy stays active."""

    rendered = communication_style_section(_inputs(agent__agent_communication_style="off"))

    assert rendered == ""


def test_off_style_is_absent_from_the_full_system_prompt() -> None:
    """End-to-end: build_system_prompt() carries no trace of the communication
    style section when the style is 'off' — not just the leaf function."""
    prompt = build_system_prompt(
        EMPTY,
        _slices(agent__agent_communication_style="off"),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )

    assert "# Keeping the user oriented" not in prompt
    assert "# Talking to the user" not in prompt


# --- User tone (MEIVA_SYSTEM_PROMPT_USER_TONE) ---


@pytest.mark.parametrize(
    ("enabled", "expect_section"),
    [
        (True, True),
        (False, False),
    ],
)
def test_user_tone_section_gating(enabled: bool, expect_section: bool) -> None:

    rendered = user_tone_section(
        _inputs(agent__prompt_user_tone_enabled=enabled, lm__llm_model="deepseek-v4-pro")
    )

    if expect_section:
        assert rendered.startswith("# Communicating with the user\n\n")
    else:
        assert rendered == ""


def test_user_tone_defaults_on_for_non_claude() -> None:

    assert user_tone_section(
        _inputs(agent__prompt_user_tone_enabled=None, lm__llm_model="deepseek-v4-pro")
    ).startswith("# Communicating with the user\n\n")


def test_user_tone_uses_strong_gemini_variant() -> None:
    """A registered gemini model gets the strong variant. The id is picked from
    the registry rather than hardcoded: a model swap (gemini-3.7-flash ->
    gemini-3.8-flash, #1535) must not break this contract test by drifting the
    id out of the model catalog."""
    from base.packages.plugin_providers import build_model_catalog

    gemini_id = next(
        model
        for model, spec in build_model_catalog(home=meiva_home()).models.items()
        if spec.provider == "gemini" and spec.spawnable
    )

    rendered = user_tone_section(
        _inputs(agent__prompt_user_tone_enabled=None, lm__llm_model=gemini_id)
    )

    assert rendered.startswith("# Communicating with the user\n\n")
    assert "trusted peer" in rendered
    assert "not a cheerleader" in rendered


def test_user_tone_defaults_off_for_claude() -> None:

    assert (
        user_tone_section(
            _inputs(agent__prompt_user_tone_enabled=None, lm__llm_model="claude-sonnet-5")
        )
        == ""
    )


def test_user_tone_claude_variant_requires_explicit_enablement() -> None:

    rendered = user_tone_section(
        _inputs(agent__prompt_user_tone_enabled=True, lm__llm_model="claude-sonnet-5")
    )

    assert "lecturing" in rendered
    assert "trusted peer" not in rendered
    assert "not a cheerleader" not in rendered


@pytest.mark.parametrize("enabled", [None, True, False])
def test_gpt_affirmative_tone_is_family_scoped_and_gated(enabled: bool | None) -> None:
    catalog = build_model_catalog(home=meiva_home())
    gpt_models = [name for name, spec in catalog.models.items() if spec.provider == "gpt"]
    assert gpt_models
    for model, spec in catalog.models.items():
        rendered = user_tone_section(
            _inputs(agent__prompt_user_tone_enabled=enabled, lm__llm_model=model)
        )
        expected = spec.provider == "gpt" and enabled is not False
        assert ("otherwise state Y directly" in rendered) == expected, model
        if expected:
            assert "concrete misunderstanding" in rendered
            assert "when it materially changes" in rendered
            assert "factual uncertainty" in rendered


def test_user_tone_unknown_model_uses_light_variant() -> None:

    assert "State conclusions and judgments directly" in user_tone_section(
        _inputs(agent__prompt_user_tone_enabled=True, lm__llm_model="unknown-model-v1")
    )


def test_user_tone_section_stays_semantic_not_api_specific() -> None:

    rendered = user_tone_section(
        _inputs(agent__prompt_user_tone_enabled=True, lm__llm_model="deepseek-v4-pro")
    )

    assert "meiva.ui." not in rendered
    assert "spawn(" not in rendered


@pytest.mark.parametrize(
    ("enabled", "expect_section"),
    [
        (True, True),
        (False, False),
    ],
)
def test_user_tone_section_is_present_in_the_full_prompt_when_enabled(
    enabled: bool, expect_section: bool
) -> None:

    prompt = build_system_prompt(
        EMPTY,
        _slices(agent__prompt_user_tone_enabled=enabled, lm__llm_model="deepseek-v4-pro"),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )

    assert ("# Communicating with the user" in prompt) is expect_section


# --- Knowledge cutoff ---


def test_knowledge_cutoff_appears_for_known_model():
    """When the current model has a knowledge cutoff,
    build_system_prompt() appends a 'Knowledge cutoff: YYYY-MM' line."""
    prompt = build_system_prompt(
        EMPTY,
        _slices(lm__llm_model="claude-sonnet-5"),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )
    assert "Knowledge cutoff: 2026-01" in prompt


def test_knowledge_cutoff_absent_for_unknown_model():
    """When the model has no knowledge cutoff, no cutoff line is
    appended — the prompt just omits it rather than crashing."""
    prompt = build_system_prompt(
        EMPTY,
        _slices(lm__llm_model="unknown-model-v1"),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )
    assert "Knowledge cutoff:" not in prompt


def test_model_knowledge_cutoff_all_entries_valid():
    """Every knowledge cutoff in the catalog is a YYYY-MM string."""
    import re

    from base.packages.plugin_providers import build_model_catalog

    cutoffs = build_model_catalog(home=meiva_home()).knowledge_cutoffs
    assert len(cutoffs) > 0
    for model, cutoff in cutoffs.items():
        assert re.match(r"^\d{4}-\d{2}$", cutoff), f"Bad format for {model}: {cutoff!r}"


def test_supported_models_all_have_cutoff():
    """Every spawnable model in the catalog has a knowledge cutoff."""
    from base.packages.plugin_providers import build_model_catalog

    catalog = build_model_catalog(home=meiva_home())
    for models in catalog.supported_models.values():
        for model in models:
            assert model in catalog.knowledge_cutoffs, (
                f"{model!r} is spawnable but has no knowledge cutoff"
            )


# --- Cross-machine delegation hint ---

# User-finalized wording, shipped verbatim — do not "improve" it.
_CROSS_MACHINE_DELEGATION_SENTENCE = (
    "When working across different machines, consider spawning an agent on "
    "the target machine and let it do the work for you, as it can access the "
    "machine's resources directly."
)


@pytest.mark.parametrize(
    ("enabled", "expect_section"),
    [
        (True, True),
        (False, False),
    ],
)
def test_cross_machine_delegation_section_gating(enabled: bool, expect_section: bool):

    rendered = cross_machine_delegation_section(
        _inputs(agent__prompt_cross_machine_delegation_enabled=enabled)
    )

    if expect_section:
        assert rendered == _CROSS_MACHINE_DELEGATION_SENTENCE
    else:
        assert rendered == ""


def test_cross_machine_delegation_section_is_verbatim():
    """The section renders the user-finalized sentence exactly — a wording
    change anywhere in the sentence fails this test on purpose."""

    rendered = cross_machine_delegation_section(
        _inputs(agent__prompt_cross_machine_delegation_enabled=True)
    )

    assert rendered == _CROSS_MACHINE_DELEGATION_SENTENCE
    assert rendered.count("machine") == 3


def test_cross_machine_delegation_section_names_no_api_detail():
    """Semantic steer only: no SDK function signatures (no `spawn(...)`),
    no concrete mechanism (no SSH) — the stable part is the rule, not the
    API, so the section must stay mechanism-free (user preference: system
    prompt sections describe semantics, not call syntax)."""

    rendered = cross_machine_delegation_section(
        _inputs(agent__prompt_cross_machine_delegation_enabled=True)
    )

    assert "spawn(" not in rendered
    assert "ssh" not in rendered.lower()


def test_cross_machine_delegation_hint_in_full_prompt_when_on():
    """End-to-end: with the toggle on (the default), the sentence is part of
    the assembled system prompt, rendered after the delegation check."""

    prompt = build_system_prompt(
        EMPTY,
        _slices(agent__prompt_cross_machine_delegation_enabled=True),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )

    assert _CROSS_MACHINE_DELEGATION_SENTENCE in prompt
    assert prompt.index(_CROSS_MACHINE_DELEGATION_SENTENCE) > prompt.index("# Before you act")


def test_cross_machine_delegation_hint_absent_from_full_prompt_when_off():
    """End-to-end: with the toggle off, the sentence is gone from the
    assembled prompt entirely."""

    prompt = build_system_prompt(
        EMPTY,
        _slices(agent__prompt_cross_machine_delegation_enabled=False),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )

    assert _CROSS_MACHINE_DELEGATION_SENTENCE not in prompt


# ── workspace section: pre-compact history dump pointer ─────────────────────


# meiva:note
# With the dump on (default), the workspace section names the `message-history/` folder and
# shows the grep recipe, the standing pointer behind "the summary dropped a detail I need".
# With it off the sentence is absent, so the prompt never points at a folder that stays empty.
def test_workspace_section_names_the_history_dump() -> None:
    on = _slices(agent__workspace_in_system_prompt=True, agent__history_dump_enabled=True)
    off = _slices(agent__workspace_in_system_prompt=True, agent__history_dump_enabled=False)

    rendered = agent_workspace_pointer(on, agent_id=1)
    assert "[label](path-or-url)" in rendered
    assert "conversation messages and `to_user.md`" in rendered
    assert "Only Markdown, images, and videos are rendered" in rendered
    assert "do not use HTML files" in rendered
    assert "message-history/" in rendered
    assert "grep -rn 'keyword' message-history/" in rendered
    assert "message-history" not in agent_workspace_pointer(off, agent_id=1)


def test_workspace_section_needs_an_agent_and_the_gate() -> None:
    gated_off = _slices(agent__workspace_in_system_prompt=False)
    gated_on = _slices(agent__workspace_in_system_prompt=True)

    assert agent_workspace_pointer(gated_off, agent_id=1) == ""
    assert agent_workspace_pointer(gated_on, agent_id=None) == ""
    rendered = agent_workspace_pointer(gated_on, agent_id=1)
    assert rendered.startswith("# Workspace")
    assert "## Doing" in rendered and "## Waiting" in rendered


# ── activation telemetry (an earlier issue) ────────────────────────────────────────


def test_plugin_prompt_section_records_an_activation(loguru_records: LogRecords) -> None:
    """A plugin section that rendered text is prompt real estate the plugin is
    spending — recorded with its length + digest, so which variant landed is
    identifiable without storing the text. A section returning "" contributed
    nothing and records nothing."""
    catalog = build_model_catalog(home=meiva_home())
    first_model = sorted(catalog.models)[0]

    def loud_section(_slices: object, *, catalog: ModelCatalog) -> str:
        return f"## Loud\n\nsomething for {sorted(catalog.models)[0]}."

    def silent_section(_slices: object, *, catalog: ModelCatalog) -> str:
        return ""

    registry = ExtensionRegistry(
        (("myplugin", PluginContributions(system_prompt_sections=(loud_section, silent_section))),)
    )
    slices = _slices()
    prompt = build_system_prompt(
        registry, slices, agent_id=1, catalog=catalog, home=meiva_home(), environ=ENVIRON
    )

    contribution = f"## Loud\n\nsomething for {first_model}."
    assert contribution in prompt
    (event,) = loguru_records.extras(event="plugin_activation")
    assert (event["plugin"], event["surface"], event["identifier"]) == (
        "myplugin",
        "systemPromptSections",
        "loud_section",
    )
    assert event["model"] == slices.brain.llm_model
    detail = event["detail"]
    assert isinstance(detail, str) and detail.startswith(f"chars={len(contribution)} sha=")


def test_long_running_operation_without_fleet():
    """An isolated agent gets cost/lifecycle guidance without loading a skill or fleet."""
    prompt = build_system_prompt(
        EMPTY,
        _slices(agent__skills_to_inject_into_system_prompt=[]),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )
    assert prompt.count("# Efficient long-running operation") == 1
    assert "## Agent-to-agent communication" not in prompt
    assert "end the turn idle" in prompt
    assert "end your own process" in prompt
    assert "required response time" in prompt
    assert "preserving required verification" in prompt


def test_harness_sdk_expand_section_exposes_restart_terminate_pause_and_identity() -> None:
    from agent.graph.prompt.system_prompt import harness_sdk_expand_section

    rendered = harness_sdk_expand_section(_inputs(agent__sdk_expand_in_system_prompt=[]))
    assert "## meiva.self" in rendered
    assert "def terminate(message: str | None = None) -> NoReturn:" in rendered
    assert "def pause_heartbeat(" in rendered
    assert "AGENT_ID: int" in rendered
    assert "MACHINE_SPEC: MachineSpec" in rendered
    assert "def compact(summary: str)" not in rendered
    assert "def restart(message: str" in rendered
    assert "def attach(" not in rendered
