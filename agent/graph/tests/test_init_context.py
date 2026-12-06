"""`init_context` node — the sole owner of the agent's standing message head.

The head is the SystemMessage plus the ordered context notes. It used to be
assembled in four hand-copied places (claim's cold start, claim's stale-pop,
claim's compact return, the auto-compact hook); the drift between those copies
is what these tests pin down now that there is one owner.
"""

import os
import random
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import psycopg
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.runtime import Runtime
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from agent.graph._init_context import init_context_node
from agent.graph.hooks.tests.scripted_model import closing_chunk
from agent.graph.llm.tests.llm_support import ScriptedModel
from agent.graph.tests.node_output import messages_of
from agent.nodes import CLAIM
from agent.preparation.question_context import (
    read_agent_open_questions,
)
from agent.state import AgentState, CapabilitiesState, ContextReset
from base.agents.context import MeivaContext
from base.agents.context.identity import AgentIdentity
from base.agents.messages.kwargs import read_meiva_kwargs
from base.agents.tests.langgraph_views import command_update
from base.api_contracts.agent_contract import Harness
from base.clock import SYSTEM_TIMERS, Clock
from base.clock.tests.seeded_rng import seeded_rng
from base.config.tests.configuration import defaults, fixture_slices
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.db.tests.identity_rows import create_agent
from base.events.live.bus import EventBus
from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_mapping, object_of, object_sequence
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog import ModelCatalog
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from base.native_process.turn_identity import HostedTurnResources
from base.packages.extensions import install_registry
from base.packages.extensions.install_registry import InstalledPackage
from base.packages.plugin_providers import build_model_catalog
from base.packages.plugins.extensions import (
    EMPTY,
    ContextNote,
    ExtensionRegistry,
    PluginContributions,
    PromptSection,
)
from base.paths import meiva_home, resolve_meiva_home, skills_dir, workspace_dir
from meiva.sdk_surface.tests.context_home import context_over_unit_home as context_over_unit_home
from meiva.tests.fixtures.pin_agent import hosted_resources as hosted_resources
from meiva.tests.fixtures.pin_agent import snapshot_clients

_PICKED_UP_AT = datetime(2026, 1, 1, tzinfo=UTC)


# meiva:note
# A fresh seeded generator for each use, so no test sees another's draws.
def _rng() -> random.Random:
    return random.Random(0)  # noqa: S311


def _config(tid: int) -> RunnableConfig:
    return {"configurable": {"thread_id": str(tid)}}


def _runtime(
    ops_pool: AsyncConnectionPool | None,
    extensions: ExtensionRegistry = EMPTY,
    *,
    resources: HostedTurnResources | None = None,
    harness: Harness = Harness.MEIVA,
    agent_id: int | None = None,
    database_gate: ProcessDbGate,
    pins: Mapping[str, object] | None = None,
    llm: BaseChatModel | None = None,
) -> Runtime[MeivaContext]:
    """`ops_pool=None` takes the container path."""
    return Runtime(
        context=MeivaContext(
            meiva_home=resolve_meiva_home(),
            environ=os.environ,
            user_home=Path.home(),
            identity=AgentIdentity(agent_id=agent_id, owns_loop=True),
            clients=snapshot_clients(),
            harness=harness,
            hosted_resources=resources,
            ops_pool=ops_pool,
            llm=llm if llm is not None else AsyncMock(),
            event_publisher=MagicMock(),
            agent=fixture_slices(pins, default_reader=defaults()),
            extensions=extensions,
            db=Database.from_settings(gate=database_gate),
            bus=EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
            catalog=build_model_catalog(home=meiva_home()),
            clock_factory=Clock.from_settings,
        )
    )


def _note(tag: str) -> HumanMessage:
    return HumanMessage(
        content=f"NOTE-{tag}",
        additional_kwargs={"meiva_msg_type": "system_note", "meiva_note_tag": tag},
    )


def _note_builder(tag: str) -> Callable[[MeivaContext], HumanMessage]:
    def build(_ctx: MeivaContext) -> HumanMessage:
        return _note(tag)

    return build


# meiva:note
# A registry whose plugin declares exactly these context notes, in this order, so ordering
# assertions do not depend on which layers happen to be enabled in the test environment. These
# runtimes carry no agent identity, so the framework's own notes opt out and only these appear.
def _registry(*tags: str) -> ExtensionRegistry:
    notes = tuple(ContextNote(_note_builder(tag), rank=rank) for rank, tag in enumerate(tags))
    return ExtensionRegistry((("demo", PluginContributions(context_notes=notes)),))


def _notes(*tags: str) -> list[HumanMessage]:
    return [_note(t) for t in tags]


def _install_skill(name: str, description: str) -> None:
    root = skills_dir(meiva_home()) / name
    root.mkdir(parents=True)
    (root / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\nBODY\n", encoding="utf-8"
    )
    install_registry.register(InstalledPackage(name=name, type="skill"), home=meiva_home())


def _tags(msgs: list[AnyMessage]) -> list[str | None]:
    return [m.additional_kwargs.get("meiva_note_tag") for m in msgs]


@pytest.fixture
def skills_unit(unit_home: Path, set_machine_identity: Callable[..., None]) -> None:
    """A per-test unit home, so `<home>/skills` is this test's own skill load dir,
    that still names its machine: the capability index the node renders needs one."""
    set_machine_identity(role="agent-runner", name="test-machine")


async def test_empty_window_lays_down_system_prompt_then_notes(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    """An empty window is the one condition that triggers establishment: the
    SystemMessage first, then the notes in registry order."""
    tid = create_agent(db_conn)
    tags = ("memory_discipline", "memory", "agent_id")
    notes = _notes(*tags)

    cmd = await init_context_node(
        AgentState(),
        _runtime(aops_pool, _registry(*tags), database_gate=database_gate),
        _config(tid),
    )

    assert cmd.update is not None

    msgs = cast("list[AnyMessage]", cmd.update["messages"])
    assert isinstance(msgs[0], SystemMessage)
    assert str(msgs[0].content) != ""
    assert msgs[1:] == notes
    assert cmd.goto == "claim"


async def test_a_plugin_declaration_reaches_the_head_through_the_context_registry(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database_gate: ProcessDbGate
) -> None:
    """A plugin's declared section and note are laid down because the turn's context carries its
    registry — and are absent from a context that carries none."""
    tid = create_agent(db_conn)

    def plugin_section(_slices: AgentSlices, *, catalog: ModelCatalog) -> str:
        return "## Declared by a plugin"

    def plugin_note(_ctx: MeivaContext) -> HumanMessage:
        return _note("declared")

    registry = ExtensionRegistry(
        (
            (
                "demo",
                PluginContributions(
                    system_prompt_sections=(PromptSection(plugin_section),),
                    context_notes=(ContextNote(plugin_note),),
                ),
            ),
        )
    )

    with_plugin = await init_context_node(
        AgentState(), _runtime(aops_pool, registry, database_gate=database_gate), _config(tid)
    )
    without = await init_context_node(
        AgentState(), _runtime(aops_pool, database_gate=database_gate), _config(tid)
    )

    declared: list[AnyMessage] = with_plugin.update["messages"]  # type: ignore[index]
    bare: list[AnyMessage] = without.update["messages"]  # type: ignore[index]
    assert "## Declared by a plugin" in str(declared[0].content)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
    assert "declared" in _tags(declared)  # pyright: ignore[reportUnknownArgumentType]
    assert "## Declared by a plugin" not in str(bare[0].content)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
    assert "declared" not in _tags(bare)  # pyright: ignore[reportUnknownArgumentType]


# meiva:note
# The agent reads a broken `sdk_expand_in_system_prompt` entry once, in the head establishment lays
# down, and the note names the entry. A second pass over the established window is the pass-through
# below, so the note cannot become per-turn noise; a compaction establishes a new window and states
# it again, which is the new window's problem to know.
async def test_a_broken_sdk_expand_entry_is_named_once_in_the_head(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    tid = create_agent(db_conn)
    runtime = _runtime(
        aops_pool,
        database_gate=database_gate,
        pins={"sdk_expand_in_system_prompt": ["shell", "context"]},
    )

    head = await init_context_node(AgentState(), runtime, _config(tid))

    msgs = messages_of(head)
    tags = _tags(msgs)
    assert "sdk_expand" in tags
    content = str(msgs[tags.index("sdk_expand")].content)
    assert "meiva.context" in content
    assert "meiva.shell" not in content

    second = await init_context_node(
        AgentState(messages=msgs, cwd=str(Path.home())), runtime, _config(tid)
    )

    assert second.update is None
    assert second.goto == "claim"


async def test_intact_window_is_a_pass_through(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    """A live conversation is left alone — no head, no re-injection, no update."""
    tid = create_agent(db_conn)
    state = AgentState(
        messages=[SystemMessage(content="sys"), HumanMessage(content="prev")],
        cwd=str(Path.home()),
    )

    cmd = await init_context_node(
        state, _runtime(aops_pool, _registry("memory"), database_gate=database_gate), _config(tid)
    )

    assert cmd.update is None
    assert cmd.goto == "claim"


async def test_parked_tail_lands_behind_the_head(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    """What a compaction parks — the summary, then any chats co-batched with it —
    is laid down after the notes, and the requester's resume is honoured."""
    tid = create_agent(db_conn)
    notes = _notes("memory", "agent_id")
    summary = HumanMessage(content="THE-SUMMARY")
    chat = HumanMessage(content="a chat that arrived with the compact")
    state = AgentState(
        context_reset=ContextReset(tail=[summary, chat], resume="before_turn"),
    )

    cmd = await init_context_node(
        state,
        _runtime(aops_pool, _registry("memory", "agent_id"), database_gate=database_gate),
        _config(tid),
    )

    assert cmd.update is not None

    msgs = cast("list[AnyMessage]", cmd.update["messages"])
    assert isinstance(msgs[0], SystemMessage)
    assert msgs[1:3] == notes
    assert msgs[3] is summary
    assert msgs[4] is chat
    assert cmd.goto == "before_turn"


async def test_consumed_reset_is_cleared(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    """The channel is written back to its default, so a later invocation cannot
    replay the same tail into a second window."""
    tid = create_agent(db_conn)
    state = AgentState(
        context_reset=ContextReset(tail=[HumanMessage(content="s")], resume="llm"),
    )

    cmd = await init_context_node(
        state, _runtime(aops_pool, _registry("memory"), database_gate=database_gate), _config(tid)
    )

    reset = cmd.update["context_reset"]  # type: ignore[index]
    assert reset.tail == []  # pyright: ignore[reportUnknownMemberType]
    assert reset.resume == "claim"  # pyright: ignore[reportUnknownMemberType]


async def test_container_mode_head_is_the_bare_prompt(
    db_conn: psycopg.Connection, database_gate: ProcessDbGate
) -> None:
    """The eval harness has no ops_pool, no workspace, and nothing the notes
    describe — its head is the system prompt alone, so an eval's context stays
    deterministic."""
    tid = create_agent(db_conn)
    # meiva:note
    # These notes would be injected if the node consulted its registry.
    registry = _registry("memory", "agent_id")

    cmd = await init_context_node(
        AgentState(), _runtime(None, registry, database_gate=database_gate), _config(tid)
    )

    assert cmd.update is not None

    msgs = cast("list[AnyMessage]", cmd.update["messages"])
    assert len(msgs) == 1
    assert isinstance(msgs[0], SystemMessage)


async def test_head_is_identical_whether_or_not_the_window_had_history(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    """The regression this node exists to prevent.

    Establishment used to run in four hand-maintained copies of the same ordered
    list, and they had drifted: the preloaded-skills note was appended at cold
    start, never popped by the stale-pop block, and missing from claim's
    post-compact list — so an agent-authored compaction silently dropped it while
    an auto-compaction kept it. With one owner and one condition (an empty
    window), every path that empties the window gets the same head.
    """
    tid = create_agent(db_conn)
    tags = (
        "memory_discipline",
        "memory",
        "agent_id",
        "agent_memory",
        "exec_timeout",
        "preloaded_skills",
    )
    registry = _registry(*tags)

    cold = await init_context_node(
        AgentState(), _runtime(aops_pool, registry, database_gate=database_gate), _config(tid)
    )
    # A compaction reaches this node the same way: the window is already empty
    # (RemoveMessage(REMOVE_ALL) applied), with the summary parked.
    post_compact = await init_context_node(
        AgentState(context_reset=ContextReset(tail=[HumanMessage(content="sum")], resume="llm")),
        _runtime(aops_pool, registry, database_gate=database_gate),
        _config(tid),
    )

    assert cold.update is not None

    cold_msgs = cast("list[AnyMessage]", cold.update["messages"])
    assert post_compact.update is not None
    compact_msgs = cast("list[AnyMessage]", post_compact.update["messages"])
    assert _tags(cold_msgs) == [None, *tags]
    # meiva:note
    # Same head, then the summary.
    assert _tags(compact_msgs) == [
        None,
        *tags,
        None,
    ]
    assert "preloaded_skills" in _tags(compact_msgs)


@pytest.mark.usefixtures("skills_unit")
async def test_established_head_records_what_the_capability_index_lists(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    """The `# Capabilities` section it renders is a snapshot of a live filesystem
    scan, so the same act has to record what that snapshot covered — otherwise
    nothing downstream can tell that a skill installed later is missing from it.
    """
    _install_skill("alpha", "Alpha desc")
    tid = create_agent(db_conn)

    cmd = await init_context_node(
        AgentState(),
        _runtime(
            aops_pool,
            _registry("memory"),
            database_gate=database_gate,
            pins={"skills_to_inject_into_system_prompt": ["*"]},
        ),
        _config(tid),
    )

    prompt = str(cmd.update["messages"][0].content)  # type: ignore[index]
    assert "- `meiva.skills.alpha` — Alpha desc" in prompt
    assert cmd.update["capabilities"].indexed == {"alpha"}  # type: ignore[index]


@pytest.mark.usefixtures("skills_unit")
async def test_a_skill_installed_after_establishment_reaches_the_next_turn(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    """The whole seam, composed: establish a window, install a skill into the
    live catalog the way an install does, and the standing SystemMessage — frozen
    — still does not mention it, while the next turn's before_llm pass does.

    The two halves are unit-tested separately; this is the one place they are
    driven in sequence, with the snapshot handed from the node that records it to
    the hook that reads it.
    """
    from agent.graph.hooks.framework import framework_hooks

    _install_skill("alpha", "Alpha desc")
    tid = create_agent(db_conn)

    established = await init_context_node(
        AgentState(),
        _runtime(
            aops_pool,
            _registry("memory"),
            database_gate=database_gate,
            pins={"skills_to_inject_into_system_prompt": ["*"]},
        ),
        _config(tid),
    )
    assert established.update is not None
    head = cast("list[AnyMessage]", established.update["messages"])

    _install_skill("beta", "Beta desc")

    # The rendered prompt is frozen — this is the bug, and it stays true.
    assert "beta" not in str(head[0].content)

    state = AgentState(messages=head, capabilities=established.update["capabilities"])  # type: ignore[index]
    drift_hook = framework_hooks()["before_turn"][-1]  # the capability-index drift check runs last
    update = await drift_hook(
        state,
        _runtime(
            aops_pool,
            _registry("memory"),
            database_gate=database_gate,
            pins={"skills_to_inject_into_system_prompt": ["*"]},
        ),
        _config(tid),
    )

    assert update is not None
    written = update["messages"]
    assert is_object_list(written)
    (note,) = written
    assert isinstance(note, HumanMessage)
    assert "- `meiva.skills.beta` — Beta desc" in note.content
    capabilities = update["capabilities"]
    assert isinstance(capabilities, CapabilitiesState)
    assert capabilities.indexed == {"alpha", "beta"}


@pytest.mark.usefixtures("skills_unit")
async def test_a_compaction_in_the_same_pass_keeps_its_summary_and_its_head(
    hosted_resources: HostedTurnResources,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    """A simultaneous skill install survives the hook-to-LLM compaction path.

    Drive the real hooks, LLM node, reducer, and context rebuilder: reminders
    defer, the LLM operation clears the old window, and the new standing head
    contains the newly installed skill along with the committed summary.
    """
    from langgraph.graph.message import add_messages

    from agent.graph.hooks.framework import framework_hooks
    from agent.hooks import make_hook_runner

    _install_skill("alpha", "Alpha desc")
    tid = create_agent(db_conn)
    registry = _registry("memory")
    pins = {
        "skills_to_inject_into_system_prompt": ["*"],
        "auto_compact_fraction": 1e-6,
        "compact_reminder_fraction": 1e-6,
    }

    established = await init_context_node(
        AgentState(),
        _runtime(
            aops_pool,
            registry,
            resources=hosted_resources,
            database_gate=database_gate,
            pins=pins,
        ),
        _config(tid),
    )

    # A skill lands mid-window, and the window is simultaneously over the
    # force-compact ceiling — one turn, both triggers.
    _install_skill("beta", "Beta desc")
    summary_text = "compacted summary " * 100
    fake_llm = ScriptedModel(scripts=[[closing_chunk(AIMessage(content=summary_text))]])

    state = AgentState(
        messages=[
            *established.update["messages"],  # type: ignore[index]
            HumanMessage(content="x" * 4000, id="h0"),
        ],
        capabilities=established.update["capabilities"],  # type: ignore[index]
    )
    cmd = await make_hook_runner(
        "before_turn", "llm", [(None, hook) for hook in framework_hooks()["before_turn"]]
    )(
        state,
        _runtime(
            aops_pool,
            registry,
            resources=hosted_resources,
            database_gate=database_gate,
            pins=pins,
            llm=fake_llm,
        ),
        _config(tid),
    )

    assert cmd.goto == "llm"
    hook_update = cast("dict[str, object]", cmd.update)
    assert (
        isinstance(hook_update, dict) and "messages" not in hook_update
    )  # Both hooks defer to the model operation.
    from agent.graph.llm.node import llm_node

    cmd = await llm_node(
        state,
        _runtime(
            aops_pool,
            registry,
            resources=hosted_resources,
            database_gate=database_gate,
            pins=pins,
            llm=fake_llm,
        ),
        _config(tid),
        rng=_rng(),
    )
    assert cmd.goto == "init_context"
    assert isinstance(cmd.update, dict)
    # The reducer that makes the bug possible. With the note deferred there is
    # nothing to append behind the wipe, so the window really is empty — which is
    # the only state this node treats as "establish me".
    committed = cast(
        "list[AnyMessage]",
        add_messages(list(state.messages), cmd.update["messages"]),  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
    )
    assert committed == []

    reestablished = await init_context_node(
        AgentState(messages=committed, context_reset=cmd.update["context_reset"]),  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
        _runtime(
            aops_pool,
            registry,
            resources=hosted_resources,
            database_gate=database_gate,
            pins=pins,
        ),
        _config(tid),
    )

    assert reestablished.update is not None

    msgs = cast("list[AnyMessage]", reestablished.update["messages"])
    assert isinstance(msgs[0], SystemMessage)
    # The rebuilt index carries the skill the deferred note would have named —
    # which is why deferring costs nothing.
    assert "- `meiva.skills.beta` — Beta desc" in str(msgs[0].content)
    # And the compaction's summary made it into the new window.
    assert summary_text in str(msgs[-1].content)


# ── checkpoint round-trip ──
# `context_reset` is the first state channel to carry messages, so the parked
# tail crosses the checkpointer between the node that parks it and the node that
# consumes it. A compaction that survived the write but lost its summary on the
# read would drop the agent's whole memory of the window it just compacted.


def test_parked_tail_survives_the_checkpoint_round_trip() -> None:
    from langchain_core.messages import HumanMessage

    serde = JsonPlusSerializer()
    parked = ContextReset(
        tail=[
            HumanMessage(
                content="the summary", additional_kwargs={"meiva_msg_type": "compact_summary"}
            ),
            HumanMessage(content="a chat co-batched with the compact"),
        ],
        resume="before_turn",
    )

    restored = object_of(serde.loads_typed, serde.dumps_typed(parked))

    assert isinstance(restored, ContextReset)
    assert [m.content for m in restored.tail] == [
        "the summary",
        "a chat co-batched with the compact",
    ]
    # The kwargs are what the timeline classifies the summary by — a bare
    # HumanMessage would render as a user turn.
    assert object_mapping(restored.tail[0].additional_kwargs)["meiva_msg_type"] == "compact_summary"
    assert restored.resume == "before_turn"


# `capabilities.indexed` crosses the checkpointer too — it is written by this
# node and read a turn later by the drift check. A snapshot that came back empty
# would make the whole installed catalog look newly installed; one that came back
# as `None` would silently disarm the check for the rest of the window.


def _round_trip(serde: JsonPlusSerializer, state: CapabilitiesState) -> CapabilitiesState:
    restored = object_of(serde.loads_typed, serde.dumps_typed(state))
    assert isinstance(restored, CapabilitiesState)
    return restored


def test_capabilities_snapshot_survives_the_checkpoint_round_trip() -> None:

    serde = JsonPlusSerializer()

    recorded = CapabilitiesState(indexed={"alpha", "web-ai:deep-research"})
    restored = _round_trip(serde, recorded)
    assert restored.indexed == {"alpha", "web-ai:deep-research"}

    # "never recorded" has to stay distinguishable from "recorded as empty":
    # they take opposite branches in the drift check.
    assert _round_trip(serde, CapabilitiesState()).indexed is None
    assert _round_trip(serde, CapabilitiesState(indexed=set())).indexed == set()


_TEXT = Jsonb({"type": "text"})


def _ask(conn: psycopg.Connection, agent_id: int, title: str, resolution: str | None = None) -> int:
    row = conn.execute(
        "INSERT INTO agent_questions (agent_id, title, question, resolved_at, resolution, reply) "
        "VALUES (%s, %s, %s, CASE WHEN %s::text IS NULL THEN NULL ELSE now() END, %s::text, "
        "CASE WHEN %s::text = 'answered' THEN 'yes' END) RETURNING id",
        (agent_id, title, _TEXT, resolution, resolution, resolution),
    ).fetchone()
    assert row is not None
    agent_question_id = object_sequence(row)[0]
    assert isinstance(agent_question_id, int)
    return agent_question_id


async def _rebuilt(
    pool: AsyncConnectionPool, gate: ProcessDbGate, agent_id: int, reset: ContextReset
) -> list[AnyMessage]:
    command = await init_context_node(
        AgentState(context_reset=reset),
        _runtime(pool, _registry("memory"), database_gate=gate),
        _config(agent_id),
    )
    assert command.update is not None
    return cast("list[AnyMessage]", command.update["messages"])


def _tail(text: str = "THE-SUMMARY") -> ContextReset:
    return ContextReset(tail=[HumanMessage(content=text)], resume=CLAIM)


def _question_notes(messages: list[AnyMessage]) -> list[str]:
    return [
        str(m.content)
        for m in messages
        if "still unanswered" in str(m.content) and read_meiva_kwargs(m).get("meiva_msg_type")
    ]


async def test_a_compaction_rebuilds_the_context_with_the_open_questions_after_the_summary(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database_gate: ProcessDbGate
) -> None:
    agent = create_agent(db_conn)
    first = _ask(db_conn, agent, "Which database?")
    _ask(db_conn, agent, "Answered one", "answered")
    _ask(db_conn, agent, "Dismissed one", "dismissed")
    _ask(db_conn, agent, "Closed one", "withdrawn")
    second = _ask(db_conn, agent, "Ship v2 now?")
    db_conn.commit()
    messages = await _rebuilt(aops_pool, database_gate, agent, _tail())
    [note] = _question_notes(messages)
    assert str(messages[-2].content) == "THE-SUMMARY"
    assert "Questions you asked the user that are still unanswered (read from the database" in note
    assert f'#{first} "Which database?"' in note and f'#{second} "Ship v2 now?"' in note
    assert "Answered one" not in note and "Dismissed one" not in note and "Closed one" not in note
    assert note.index(f"#{first}") < note.index(f"#{second}")


async def test_no_note_without_open_questions_or_without_a_summary_tail(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database_gate: ProcessDbGate
) -> None:
    agent = create_agent(db_conn)
    _ask(db_conn, agent, "Answered", "answered")
    db_conn.commit()
    assert _question_notes(await _rebuilt(aops_pool, database_gate, agent, _tail())) == []
    _ask(db_conn, agent, "Still open")
    db_conn.commit()
    assert _question_notes(await _rebuilt(aops_pool, database_gate, agent, ContextReset())) == []


async def test_a_fork_shows_only_its_own_questions(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database_gate: ProcessDbGate
) -> None:
    source, fork = create_agent(db_conn), create_agent(db_conn)
    _ask(db_conn, source, "The source agent's question")
    own = _ask(db_conn, fork, "The fork's own question")
    db_conn.commit()
    [note] = _question_notes(await _rebuilt(aops_pool, database_gate, fork, _tail()))
    assert f'#{own} "The fork\'s own question"' in note
    assert "source agent" not in note
    assert (
        _question_notes(await _rebuilt(aops_pool, database_gate, create_agent(db_conn), _tail()))
        == []
    )


async def test_a_database_failure_leaves_the_list_out_and_reports_it(
    loguru_records: LogRecords,
) -> None:
    class BrokenDb:
        def connect(self) -> object:
            raise TimeoutError("pool timed out")

    context = replace(
        _runtime(None, database_gate=cast("ProcessDbGate", object())).context,
        db=cast("Database", BrokenDb()),
    )
    assert await read_agent_open_questions(context, 7) == []
    assert loguru_records.events("open_questions_unavailable")


async def test_the_built_in_loop_writes_only_messages_and_no_instructions_file(
    database_gate: ProcessDbGate,
) -> None:
    command = await init_context_node(
        AgentState(), _runtime(None, database_gate=database_gate), _config(4244)
    )

    update = command_update(command)
    assert "messages" in update
    assert "harness_inputs" not in update
    assert not (workspace_dir(4244, home=meiva_home()) / "meiva_instructions.md").exists()
