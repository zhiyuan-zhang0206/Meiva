"""Gating logic for framework-owned system-prompt sections.

`invest_in_the_future_section` is gated by `prompt_invest_future_enabled`
(MEIVA_SYSTEM_PROMPT_INVEST_FUTURE). The section renders when it is on, is
suppressed when it is off, and defaults on through the per-model floor.
"""

import os
import re

import pytest

from agent.preparation.prompt.live import LiveSdk, SectionInputs
from agent.preparation.prompt.skill_selection import SkillView
from agent.preparation.prompt.system_prompt import (
    FRAMEWORK_SECTIONS,
    HARNESS_FRAMEWORK_SECTIONS,
    INVEST_IN_THE_FUTURE_SECTION,
    RANK_MEMORY_DISCIPLINE,
    FrameworkSection,
    agent_workspace_pointer,
    build_harness_system_prompt,
    build_system_prompt,
    codeact_section,
    invest_in_the_future_section,
    keep_it_simple_section,
    temporal_awareness_section,
    ui_delivery_section,
    user_tone_section,
)
from base.config.tests.configuration import defaults, fixture_slices
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog import ModelCatalog
from base.log.tests.log_records import LogRecords
from base.packages.plugin_providers import build_model_catalog
from base.packages.plugins.extensions import (
    EMPTY,
    ExtensionRegistry,
    PluginContributions,
    PromptSection,
)
from base.paths import meiva_home

ENVIRON = dict(os.environ)


def _slices(*, llm_model: str = "deepseek-flash", **changes: object) -> AgentSlices:
    return fixture_slices({"llm_model": llm_model}, default_reader=defaults(**changes))


def _inputs(*, llm_model: str = "deepseek-flash", **changes: object) -> SectionInputs:
    live = LiveSdk(SkillView(("*",), (), (), ()), (), ())
    return SectionInputs(
        _slices(llm_model=llm_model, **changes), build_model_catalog(home=meiva_home()), live
    )


@pytest.mark.parametrize(
    "sections",
    [FRAMEWORK_SECTIONS, HARNESS_FRAMEWORK_SECTIONS],
    ids=["framework", "harness"],
)
def test_every_registered_section_renders_from_the_same_inputs(
    sections: tuple[FrameworkSection, ...],
) -> None:
    inputs = _inputs()

    rendered = [section.build(inputs) for section in sections]

    assert all(isinstance(text, str) for text in rendered)
    assert len(rendered) == len(sections)
    assert any(text for text in rendered)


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


# --- User tone (MEIVA_SYSTEM_PROMPT_USER_TONE) ---


def _first_spawnable_model(provider: str) -> str:
    return next(
        model
        for model, spec in build_model_catalog(home=meiva_home()).models.items()
        if spec.provider == provider and spec.spawnable
    )


@pytest.mark.parametrize(
    ("enabled", "expect_section"),
    [
        (True, True),
        (False, False),
    ],
)
def test_user_tone_section_gating(enabled: bool, expect_section: bool) -> None:
    gemini_id = _first_spawnable_model("gemini")

    rendered = user_tone_section(
        _inputs(agent__prompt_user_tone_enabled=enabled, llm_model=gemini_id)
    )

    if expect_section:
        assert rendered.startswith("# Communicating with the user\n\n")
    else:
        assert rendered == ""


def test_user_tone_uses_strong_gemini_variant() -> None:
    """A registered gemini model gets the strong variant. The id is picked from
    the registry rather than hardcoded: a model swap (gemini-3.7-flash ->
    gemini-3.8-flash, #1535) must not break this contract test by drifting the
    id out of the model catalog."""
    gemini_id = _first_spawnable_model("gemini")

    rendered = user_tone_section(_inputs(agent__prompt_user_tone_enabled=None, llm_model=gemini_id))

    assert rendered.startswith("# Communicating with the user\n\n")
    assert "trusted peer" in rendered
    assert "not a cheerleader" in rendered


@pytest.mark.parametrize("enabled", [None, True, False])
@pytest.mark.parametrize("model", ["claude-sonnet-5", "deepseek-v4-pro", "unknown-model-v1"])
def test_user_tone_is_omitted_for_non_gemini_gpt_models(enabled: bool | None, model: str) -> None:
    assert (
        user_tone_section(_inputs(agent__prompt_user_tone_enabled=enabled, llm_model=model)) == ""
    )


@pytest.mark.parametrize("enabled", [None, True, False])
def test_gpt_affirmative_tone_is_family_scoped_and_gated(enabled: bool | None) -> None:
    catalog = build_model_catalog(home=meiva_home())
    gpt_models = [name for name, spec in catalog.models.items() if spec.provider == "gpt"]
    assert gpt_models
    for model, spec in catalog.models.items():
        rendered = user_tone_section(
            _inputs(agent__prompt_user_tone_enabled=enabled, llm_model=model)
        )
        expected = spec.provider == "gpt" and enabled is not False
        assert ("otherwise state Y directly" in rendered) == expected, model
        if expected:
            assert "concrete misunderstanding" in rendered
            assert "when it materially changes" in rendered
            assert "factual uncertainty" in rendered
        if spec.provider not in ("gemini", "gpt"):
            assert rendered == "", model


@pytest.mark.parametrize("provider", ["gemini", "gpt"])
def test_user_tone_section_stays_semantic_not_api_specific(provider: str) -> None:
    rendered = user_tone_section(
        _inputs(agent__prompt_user_tone_enabled=True, llm_model=_first_spawnable_model(provider))
    )

    assert rendered.startswith("# Communicating with the user\n\n")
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
    gemini_id = _first_spawnable_model("gemini")

    prompt = build_system_prompt(
        EMPTY,
        _slices(agent__prompt_user_tone_enabled=enabled, llm_model=gemini_id),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )

    assert ("# Communicating with the user" in prompt) is expect_section


@pytest.mark.parametrize("model", ["claude-sonnet-5", "deepseek-v4-pro"])
def test_user_tone_section_is_absent_in_full_prompt_for_other_families(model: str) -> None:
    prompt = build_system_prompt(
        EMPTY,
        _slices(agent__prompt_user_tone_enabled=True, llm_model=model),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )

    assert "# Communicating with the user" not in prompt


# --- Knowledge cutoff ---


def test_knowledge_cutoff_appears_for_known_model():
    """When the current model has a knowledge cutoff,
    build_system_prompt() appends a 'Knowledge cutoff: YYYY-MM' line."""
    prompt = build_system_prompt(
        EMPTY,
        _slices(llm_model="claude-sonnet-5"),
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
        _slices(llm_model="unknown-model-v1"),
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


# ── workspace section: pre-compact history dump pointer ─────────────────────


# meiva:note
# With the dump on (default), the workspace section names the `message-history/` folder and
# shows the grep recipe, the standing pointer behind "the summary dropped a detail I need".
# With it off the sentence is absent, so the prompt never points at a folder that stays empty.
def test_workspace_section_names_the_history_dump() -> None:
    on = _slices(agent__workspace_in_system_prompt=True, agent__history_dump_enabled=True)
    off = _slices(agent__workspace_in_system_prompt=True, agent__history_dump_enabled=False)

    rendered = agent_workspace_pointer(on, agent_id=1)
    assert "Markdown links are clickable in your conversation and this document" in rendered
    assert "linked images and videos render directly" in rendered
    assert "to_user.html" not in rendered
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
        return f"\n## Loud\n\nsomething for {sorted(catalog.models)[0]}.\n"

    def silent_section(_slices: object, *, catalog: ModelCatalog) -> str:
        return ""

    registry = ExtensionRegistry(
        (
            (
                "myplugin",
                PluginContributions(
                    system_prompt_sections=(
                        PromptSection(loud_section),
                        PromptSection(silent_section),
                    )
                ),
            ),
        )
    )
    slices = _slices()
    prompt = build_system_prompt(
        registry, slices, agent_id=1, catalog=catalog, home=meiva_home(), environ=ENVIRON
    )

    contribution = f"## Loud\n\nsomething for {first_model}."
    assert contribution in prompt
    assert "\n\n\n" not in prompt
    (event,) = loguru_records.extras(event="plugin_activation")
    assert (event["plugin"], event["surface"], event["identifier"]) == (
        "myplugin",
        "systemPromptSections",
        "loud_section",
    )
    assert event["model"] == slices.brain.llm_model
    detail = event["detail"]
    assert isinstance(detail, str) and detail.startswith(f"chars={len(contribution) + 2} sha=")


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
    assert "Sidebar visibility is independent" in prompt
    assert "End the turn when awaiting a peer" in prompt
    assert "Deliver the result and end the turn when done" in prompt
    assert "Python `script` in `meiva.schedules`" in prompt
    assert "`meiva.shell.run_background` or `meiva.shell.sessions`" in prompt
    assert "waiting conditions in `ongoing.md` or personal memory" in prompt


def test_harness_sdk_expand_section_exposes_identity() -> None:
    from agent.preparation.prompt.system_prompt import harness_sdk_expand_section

    rendered = harness_sdk_expand_section(_inputs(agent__sdk_expand_in_system_prompt=[]))
    assert "## meiva.self" in rendered
    assert "def terminate(" not in rendered
    assert "AGENT_ID: int" in rendered
    assert "MACHINE_SPEC: MachineSpec" in rendered
    assert "def compact(summary: str)" not in rendered
    assert "def restart(" not in rendered
    assert "def attach(" not in rendered


@pytest.mark.parametrize("builder", ["native", "harness"])
def test_section_ordering_places_memory_after_keep_it_simple_and_capabilities_last(
    builder: str,
) -> None:
    def custom_plugin_section(_slices: AgentSlices, *, catalog: ModelCatalog) -> str:
        del catalog
        return "# Custom plugin behavior\n\nAlways runs before capabilities."

    def promoted_memory_section(_slices: AgentSlices, *, catalog: ModelCatalog) -> str:
        del catalog
        return "# Remembering across sessions\n\nPromoted via rank."

    registry = ExtensionRegistry(
        (
            (
                "custom",
                PluginContributions(system_prompt_sections=(PromptSection(custom_plugin_section),)),
            ),
            (
                "z_memory",
                PluginContributions(
                    system_prompt_sections=(
                        PromptSection(promoted_memory_section, rank=RANK_MEMORY_DISCIPLINE),
                    )
                ),
            ),
        )
    )
    slices = _slices(llm_model="claude-sonnet-5")
    catalog = build_model_catalog(home=meiva_home())
    if builder == "native":
        prompt = build_system_prompt(
            registry, slices, agent_id=1, catalog=catalog, home=meiva_home(), environ=ENVIRON
        )
    else:
        prompt = build_harness_system_prompt(
            registry, slices, agent_id=1, catalog=catalog, home=meiva_home(), environ=ENVIRON
        )

    headings = [line for line in prompt.splitlines() if line.startswith("# ")]
    keep_idx = headings.index("# Keep It Simple")
    memory_idx = headings.index("# Remembering across sessions")
    reply_idx = headings.index("# Responding to the user")
    workspace_idx = headings.index("# Workspace")
    custom_idx = headings.index("# Custom plugin behavior")
    capabilities_idx = headings.index("# Capabilities")

    assert memory_idx == keep_idx + 1, headings
    assert reply_idx > memory_idx, headings
    assert workspace_idx < custom_idx < capabilities_idx, headings
    assert capabilities_idx == len(headings) - 1, headings
    assert prompt.index("# Capabilities") < prompt.index("Knowledge cutoff: 2026-01")


@pytest.mark.parametrize(("mode", "visible"), [("prefix", False), ("naive", False), ("sdk", True)])
def test_sdk_expand_section_hides_ui_publish_outside_sdk_delivery_mode(
    mode: str, visible: bool
) -> None:
    from agent.preparation.prompt.system_prompt import (
        harness_sdk_expand_section,
        sdk_expand_section,
    )

    inputs = _inputs(agent__sdk_expand_in_system_prompt=["ui"], agent__user_delivery_mode=mode)
    for rendered in (sdk_expand_section(inputs), harness_sdk_expand_section(inputs)):
        assert "## meiva.ui" in rendered
        assert "def ask(" in rendered
        assert ("def publish(" in rendered) is visible
