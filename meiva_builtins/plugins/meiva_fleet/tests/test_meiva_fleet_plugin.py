import importlib
import inspect
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import meiva
import meiva.agents
from agent.preparation.prompt.system_prompt import build_system_prompt
from base.agents.incarnation.host_sdk import (
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
    SpawnAccepted,
    SpawnAgent,
)
from base.config.tests.configuration import defaults, fixture_slices
from base.host.env.agent_slices import AgentSlices
from base.lm.providers.registry import build_model_catalog
from base.packages.plugins.extensions import EMPTY
from base.paths import meiva_home
from meiva.sdk_surface.installation import installed
from meiva.tests.fixtures.host_sdk import bound_host
from meiva_builtins.plugins.meiva_fleet.tests.registry_support import (
    fleet_registry,
    installed_fleet_surface,
)

ENVIRON = dict(os.environ)


def _fleet_slices(**changes: Any) -> AgentSlices:
    installation = installed()
    assert installation is not None
    return fixture_slices(
        plugin_configs=installation.configs,
        default_reader=defaults(**changes),
    )


@pytest.fixture
def load_activity_plugin() -> Iterator[None]:
    with installed_fleet_surface():
        yield


def test_plugin_registers_prompt_section(load_activity_plugin: None):
    prompt = build_system_prompt(
        fleet_registry(),
        _fleet_slices(),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )
    assert "meiva.agents.send_message" in prompt
    assert "send the result to the agent who delegated it" in prompt
    assert "without courtesy ACKs" in prompt


def test_prompt_assigns_shared_milestone_reporting(load_activity_plugin: None):
    prompt = build_system_prompt(
        fleet_registry(),
        _fleet_slices(),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )

    assert prompt.count("one reporter per milestone") == 1
    assert "Message another agent only when they must reply" in prompt
    assert "directly to whoever must act" in prompt


def test_prompt_section_states_the_message_threshold(load_activity_plugin: None):
    prompt = build_system_prompt(
        fleet_registry(),
        _fleet_slices(),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )
    assert prompt.count("Message another agent only when they must reply") == 1
    assert (
        "Message another agent only when they must reply, decide, act, or know something to "
        "continue"
    ) in prompt
    assert "Say what happened, what you need, and what breaks without it" in prompt


def test_enabled_fleet_preserves_parallel_work_policy(load_activity_plugin: None):
    prompt = build_system_prompt(
        fleet_registry(),
        _fleet_slices(agent__prompt_delegation_check_enabled=True),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )
    assert "Use `meiva-workflow` to choose how to work" in prompt
    assert prompt.count("Proactively parallelize independent work.") == 1
    assert "Do not let a separate piece of work queue behind your current one" in prompt
    assert "spawn a fresh agent with a written brief when it does not." in prompt
    for instruction in (
        "Doing everything yourself is the fallback",
        "spawn one agent per part",
        "delegation is the expected pattern",
        "Progress and conclusions go to your manager",
        "enabling Fleet does not require delegation",
        "parallelizable work does not require delegation",
    ):
        assert instruction not in prompt


def test_fleet_does_not_duplicate_core_lifecycle(load_activity_plugin: None):
    from meiva_builtins.plugins.meiva_fleet.agent_runtime import fleet_self_section

    section = fleet_self_section(_fleet_slices(), catalog=build_model_catalog(home=meiva_home()))
    prompt = build_system_prompt(
        fleet_registry(),
        _fleet_slices(),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )
    assert "# Efficient long-running operation" not in section
    assert prompt.count("# Efficient long-running operation") == 1
    assert "send the result to the agent who delegated it" in section
    assert "`meiva-fleet` for coordination" in section


def test_fleet_operating_contract_is_loaded_on_demand(load_activity_plugin: None):
    from meiva_builtins.plugins.meiva_fleet import agent_runtime

    section = agent_runtime.fleet_self_section(
        _fleet_slices(), catalog=build_model_catalog(home=meiva_home())
    )
    skill_directory = Path(agent_runtime.__file__).parent / "skills" / "meiva-fleet"
    skill = (skill_directory / "SKILL.md").read_text()
    contract = (skill_directory / "reference" / "operating-contract.md").read_text()
    assert "Load `meiva-fleet` for coordination" in section
    assert "reference/operating-contract.md" in skill
    for obligation in (
        "When you accept delegated work",
        "One reporter per milestone",
        "When the user approves your plan or tells you to start",
    ):
        assert obligation in contract
        assert obligation not in section


def test_fleet_contract_preserves_numeric_identifier_prefixes():
    from meiva_builtins.plugins.meiva_fleet import agent_runtime

    contract = (
        Path(agent_runtime.__file__).parent
        / "skills"
        / "meiva-fleet"
        / "reference"
        / "operating-contract.md"
    ).read_text()
    for identifier in ("Meiva #<id>", "issue #<id>", "PR #<id>"):
        assert identifier in contract
    assert "A bare number is ambiguous" in contract


def test_fleet_guidance_absent_when_plugin_disabled(**changes: Any):
    prompt = build_system_prompt(
        EMPTY,
        fixture_slices(
            default_reader=defaults(**changes),
        ),
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )

    assert "## Fleet" not in prompt
    assert "One reporter per milestone" not in prompt


def test_spawn_takes_label_without_a_plugin_layer(load_activity_plugin: None):
    assert [p for p, _ in meiva.extend.stack("agents.spawn")] == []
    assert "label" in inspect.signature(meiva.agents.spawn).parameters


def test_core_spawn_owns_the_label_keyword():
    importlib.reload(meiva.agents)
    assert meiva.agents.spawn.__module__ == "meiva.agents"
    assert "label" in inspect.signature(meiva.agents.spawn).parameters


def test_plugin_keeps_core_ask_without_legacy_notice_members(load_activity_plugin: None):
    assert callable(meiva.ui.ask)
    assert "ask" in meiva.ui.__all_for_meiva__
    assert not hasattr(meiva.ui, "notify")
    assert not hasattr(meiva.ui, "edit_notice")
    assert not hasattr(meiva.ui, "dismiss_notice")
    assert not {"notify", "edit_notice", "dismiss_notice"}.intersection(meiva.ui.__all_for_meiva__)


def _spawned(request: HostSDKRequest) -> HostSDKResult | HostSDKRefusal:
    assert isinstance(request, SpawnAgent)
    return SpawnAccepted(alias=42)


def test_fleet_spawn_reaches_the_host_with_its_child_profile(load_activity_plugin: None) -> None:
    with bound_host(_spawned) as host:
        assert (
            meiva.agents.spawn(
                config_overlay={
                    "harness": "codex",
                    "llm_model": "gpt-6.2-sol",
                    "reasoning_effort": "medium",
                },
                prompt="one goal",
                operation_key="spawn-1",
            )
            == 42
        )
    [sent] = host.requests
    assert isinstance(sent, SpawnAgent)
    assert (sent.operation_key, sent.model, sent.reasoning_effort, sent.label) == (
        "spawn-1",
        "gpt-6.2-sol",
        "medium",
        None,
    )
    assert "idempotency_key" not in inspect.signature(meiva.agents.spawn).parameters


def test_fleet_spawn_refuses_a_fork_and_obsolete_keywords(load_activity_plugin: None) -> None:
    with bound_host(_spawned) as host:
        with pytest.raises(ValueError, match="fresh Agent"):
            meiva.agents.spawn(fork_from=1, config_overlay={"llm_model": "gpt-6.2-sol"})
        assert "require_idempotency" not in inspect.signature(meiva.agents.spawn).parameters
        obsolete: dict[str, Any] = {"require_idempotency": True}
        with pytest.raises(TypeError, match="require_idempotency"):
            meiva.agents.spawn(**obsolete)
    assert host.requests == []


def test_fleet_declares_compact_preparation_in_its_manifest() -> None:
    from pathlib import Path

    from base.packages.plugins.gate import check_manifest
    from base.packages.plugins.loading.registry import FACE_KEYS
    from meiva_builtins.plugins.meiva_fleet import agent_runtime

    contribution = agent_runtime.contribute()
    assert [fn.__name__ for fn in contribution.compact_reminder_sections] == [
        "fleet_compact_reminder"
    ]
    check_manifest(
        "meiva_fleet", Path(agent_runtime.__file__).parent, contribution, FACE_KEYS["agent_runtime"]
    )


# meiva:note
def test_fleet_declares_no_notification_category() -> None:
    from pathlib import Path

    from base.packages.plugins.manifest import load_manifest
    from meiva_builtins.plugins.meiva_fleet import agent_runtime

    manifest = load_manifest(Path(agent_runtime.__file__).parent)

    assert not manifest.contributions.get("notifications")


def test_an_external_harness_is_told_to_prefer_meiva_questions_over_its_own() -> None:
    from base.api_contracts.agent_contract import Harness
    from meiva_builtins.plugins.meiva_fleet import agent_runtime

    (contribution,) = agent_runtime.contribute().harness_contributions
    assert Harness.CODEX in contribution.harnesses
    (rule,) = contribution.overlaps
    assert "`meiva.ui.ask`" in rule
    assert "ask-user" in rule
