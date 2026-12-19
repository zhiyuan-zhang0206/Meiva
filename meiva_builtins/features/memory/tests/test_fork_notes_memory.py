"""The meiva_memory notes on a fork: identity notes are on_fork, the cluster index is not, and a fork rebuild keeps a single copy of each note and the prefix bytes."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AnyMessage, BaseMessage, HumanMessage, SystemMessage

from agent.messages import NoteTag
from agent.messages.guard import guarded_add_messages
from agent.preparation.inbound import prepare_external_inbound
from base.agents.context import MeivaContext, MeivaHarnessHostPrompt
from base.agents.context.extensions import ContextNote, ExtensionRegistry
from base.agents.context.identity import AgentIdentity
from base.agents.messages.inbound import ClaimedInbound
from base.agents.questions.model import OpenQuestion
from base.clock.tests.fakes import system_clock
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths.home import resolve_meiva_home
from meiva.input_composer.prompt.context_notes import FRAMEWORK_NOTES

_FORKED_ID = 42


@pytest.fixture(autouse=True)
def memory_plugin() -> Any:
    """The meiva_memory agent-runtime face; its `contribute()` declares the memory
    notes (mirrors meiva_builtins/features/memory/tests/test_meiva_memory_notes.py)."""
    from meiva_builtins.features.memory import agent_runtime as _plugin

    return _plugin


def _registry(memory_plugin: Any) -> ExtensionRegistry:
    """The registry the loader would build with only this plugin enabled."""
    return ExtensionRegistry((("meiva_memory", memory_plugin.contribute()),))


def _entry_by_name(memory_plugin: Any, name: str) -> ContextNote:
    """The entry whose builder is `name`, among the framework's notes and the plugin's."""
    entries = [
        e
        for e in (*FRAMEWORK_NOTES, *(n for _p, n in _registry(memory_plugin).context_notes()))
        if e.build.__name__ == name
    ]
    assert entries, f"no context note declared as {name}"
    return entries[-1]


def test_agent_identity_notes_are_on_fork(memory_plugin: Any) -> None:
    assert _entry_by_name(memory_plugin, "agent_id_note").on_fork is True
    assert _entry_by_name(memory_plugin, "preloaded_skills_note").on_fork is True
    assert _entry_by_name(memory_plugin, "per_agent_memory_note").on_fork is True


def test_cluster_memory_index_is_not_on_fork(memory_plugin: Any) -> None:
    assert _entry_by_name(memory_plugin, "memory_index_note").on_fork is False


# meiva:note
# The fork's own notes are what the host prepends to the forked agent's next turn: the lifecycle
# marker, then every on_fork note rendered for the new agent. The inherited prefix is never edited,
# so the provider's prompt cache over it survives the fork. The host hands the new agent its own
# label and workspace (`MeivaHarnessHostPrompt`), so no note reads a database; the ancestor chain the
# inherited-memory note reads from the gateway is switched off, as the source had none.
async def _no_questions() -> Sequence[OpenQuestion]:
    return ()


def _fork_graft(
    memory_plugin: Any, machine: MachineIdentityReader, home: Path
) -> list[BaseMessage]:
    ctx = MeivaContext(
        identity=AgentIdentity(agent_id=_FORKED_ID, owns_loop=True),
        machine=machine,
        agent=fixture_slices({"memory_inherit_depth": 0}, default_reader=defaults()),
        clock_factory=system_clock,
        meiva_home=resolve_meiva_home(),
        user_home=home,
        environ={},
        extensions=_registry(memory_plugin),
        meiva_harness_host_prompt=MeivaHarnessHostPrompt(
            home / "workspace", "forked", _no_questions
        ),
    )
    fork = ClaimedInbound(
        id=1, agent_id=_FORKED_ID, content="", kind="fork", source="agent:7", payload=None
    )
    return prepare_external_inbound(ctx, fork)


def _tagged(tag: NoteTag, content: str, id: str) -> HumanMessage:
    return HumanMessage(
        content=f"<system_note>\n{content}\n</system_note>",
        id=id,
        additional_kwargs={"meiva_msg_type": "system_note", "meiva_note_tag": tag.value},
    )


def test_a_fork_keeps_the_source_notes_and_grafts_its_own(
    memory_plugin: Any, machine_identity: MachineIdentityReader, tmp_path: Path
) -> None:
    inherited: list[AnyMessage] = [
        SystemMessage(content="sys"),
        _tagged(NoteTag.AGENT_ID, "old agent id", "note-old-id"),
        _tagged(NoteTag.AGENT_MEMORY, "source's memory", "note-old-mem"),
        _tagged(NoteTag.INHERITED_MEMORY, "source's inherited memory", "note-old-inherit"),
        _tagged(NoteTag.PRELOADED_SKILLS, "source's preloaded skills", "note-old-preload"),
        _tagged(NoteTag.MEMORY, "shared pool index", "note-cluster-index"),
    ]

    msgs = guarded_add_messages(
        list(inherited), _fork_graft(memory_plugin, machine_identity, tmp_path)
    )

    assert [m.id for m in msgs[: len(inherited)]] == [m.id for m in inherited]
    assert [m.content for m in msgs[: len(inherited)]] == [m.content for m in inherited]
    tags = [m.additional_kwargs.get("meiva_note_tag") for m in msgs[len(inherited) :]]
    assert tags == ["lifecycle_fork", "agent_id", "agent_memory"]


def test_a_fork_keeps_the_whole_inherited_prefix(
    memory_plugin: Any, machine_identity: MachineIdentityReader, tmp_path: Path
) -> None:
    inherited: list[AnyMessage] = [
        SystemMessage(content="sys"),
        _tagged(NoteTag.MEMORY, "shared pool index (kept)", "note-cluster"),
        _tagged(NoteTag.AGENT_ID, "old agent id", "note-old-id"),
        _tagged(NoteTag.AGENT_MEMORY, "source's memory", "note-old-mem"),
        _tagged(NoteTag.PRELOADED_SKILLS, "source's preloaded skills", "note-old-preload"),
        HumanMessage(content="conversation tail"),
    ]

    msgs = guarded_add_messages(
        list(inherited), _fork_graft(memory_plugin, machine_identity, tmp_path)
    )

    assert [m.id for m in msgs[: len(inherited)]] == [m.id for m in inherited]
    assert [m.content for m in msgs[: len(inherited)]] == [m.content for m in inherited]
    grafted_tags = [m.additional_kwargs.get("meiva_note_tag") for m in msgs[len(inherited) :]]
    assert grafted_tags[0] == "lifecycle_fork"
    assert set(grafted_tags[1:]) == {"agent_id", "agent_memory"}
