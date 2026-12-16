# meiva:note
# claim node unit tests.
#
# claim node is the core dispatcher of the newly designed 6-Node topology — it decides
# state updates and routing based on inbound kind. These tests cover each kind case, using
# a real DB (adb_conn fixture) + mock LLM.
#
# Coverage includes:
# - dispatch of various kinds (chat / compact_summary / compact_request /
#   terminate / restart / resurrect / unknown)
# - short-path: first SELECT already has inbound, does not enter wait branch
# - long-await: first SELECT empty, agents.status switched 'idling' → wait → INSERT
#   wake up → take batch → switch back 'running'
#
# Not tested:
# - Redis pub/sub wake integration for ops_db AsyncConnection (tested in test_db.py)
# - auto-compact behavior (now a before_llm hook, tests in agent/tests/test_compact.py)

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.runtime import Runtime

from agent.graph import claim_node
from agent.graph.claim.tests.claim_support import (
    make_runtime,
    queue_inbound,
    thread_config,
)
from agent.messages import NoteTag, system_note_message
from agent.state import AgentState
from base.agents.context import MeivaContext
from base.agents.messages.inbound import ClaimedInbound
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.tests.langgraph_views import command_update, update_messages
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.db.code_version_gate import ProcessDbGate
from base.packages.plugins.extensions import ContextNote, ExtensionRegistry, PluginContributions

_TID = 7

_PICKED_UP_AT = datetime(2026, 1, 1, tzinfo=UTC)


# Almost all claim tests are short-path dispatch: the inbound is INSERTed before
# claim_node runs, so its first SELECT gets the batch — pure DB side-effect +
# routing assertions, deterministic and parallel-safe (each xdist worker has its
# own throwaway DB). Only the handful that park in the real wait_for_inbound /
# _wait_for_batch loop and depend on a real Redis pub/sub wake keep
# `@pytest.mark.flaky` to run serial.


# ────────────────────────────────────────────────────────────────────────
# Memory index injection — the standing MEMORY.md pointer is put in front of
# the agent at the two context-(re)establishment moments: cold start (first
# human message) and right after a compact summary. Persists in between;
# re-injected after compact because REMOVE_ALL wipes the prior copy.


def _agent_memory_note(_ctx: MeivaContext) -> HumanMessage:
    return system_note_message(
        content="the new agent's memory",
        tag=NoteTag.AGENT_MEMORY,
        picked_up_at=_PICKED_UP_AT,
        inputs=TimestampPolicy.off(),
    )


# meiva:note
# The fork's own notes come from what the plugins declare: a registry whose plugin contributes
# these `on_fork` notes, ranked in the order given.
def _runtime_with_fork_notes(
    rows: list[ClaimedInbound],
    database_gate: ProcessDbGate,
    *builders: Callable[[MeivaContext], HumanMessage],
) -> Runtime[MeivaContext]:
    runtime = make_runtime(inbox=rows, database_gate=database_gate)
    registry = ExtensionRegistry(
        (
            (
                "fork-notes",
                PluginContributions(
                    context_notes=tuple(
                        ContextNote(build=build, on_fork=True, rank=rank)
                        for rank, build in enumerate(builders)
                    )
                ),
            ),
        )
    )
    return Runtime(context=replace(runtime.context, extensions=registry))


async def test_claim_fork_kind_appends_identity_marker_and_continues(
    *,
    database_gate: ProcessDbGate,
):
    """fork inbound (delivered to the new process by spawn_agent on fork) → claim appends
    identity marker: contains the fork source from source (agent:M) + new agent's own id (N) +
    'inherited' wording + goto BEFORE_LLM. Simulates forked checkpoint: messages non-empty
    (inherited history from source agent), so no SystemMessage injection; marker appended at
    the end, then the owner's identity note the Native owner prompt renders (fork_notes
    membership is pinned in test_fork_notes.py, an earlier issue)."""
    tid = _TID
    rows: list[ClaimedInbound] = []
    queue_inbound(rows, tid, "", "fork", source="agent:7")

    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys"), HumanMessage(content="inherited")]),
        _runtime_with_fork_notes(rows, database_gate),
        thread_config(tid),
    )

    assert cmd.goto == "before_turn"
    update = command_update(cmd)
    msgs = update_messages(update)
    from agent.messages.guard import guarded_add_messages

    assert len(msgs) == 2
    assert [m.additional_kwargs.get("meiva_note_tag") for m in msgs] == [
        "lifecycle_fork",
        "agent_id",
    ]
    lifecycle = msgs[0]
    merged = guarded_add_messages(
        [SystemMessage(content="sys"), HumanMessage(content="inherited")],
        msgs,
    )
    assert [m.content for m in merged[:2]] == ["sys", "inherited"]
    assert isinstance(lifecycle, HumanMessage)
    assert isinstance(lifecycle.content, str)
    content = lifecycle.content
    # fork source (M=7, from source) + new agent's own id (N=tid, from config)
    assert "forked from agent:7" in content
    assert f"id {tid}" in content
    assert "inherited from agent:7" in content
    assert lifecycle.additional_kwargs.get("meiva_msg_type") == "system_note"
    assert lifecycle.additional_kwargs.get("meiva_note_tag") == "lifecycle_fork"


async def test_claim_fork_preserves_the_inherited_prefix(
    *,
    database_gate: ProcessDbGate,
):
    tid = _TID
    rows: list[ClaimedInbound] = []
    queue_inbound(rows, tid, "", "fork", source="agent:7")

    def _tagged(tag: NoteTag, content: str, id: str) -> HumanMessage:
        return HumanMessage(
            content=f"<system_note>\n{content}\n</system_note>",
            id=id,
            additional_kwargs={"meiva_msg_type": "system_note", "meiva_note_tag": tag.value},
        )

    old_id = _tagged(NoteTag.AGENT_ID, "old agent id", "note-old-id")
    old_mem = _tagged(NoteTag.AGENT_MEMORY, "source's memory", "note-old-mem")
    old_preload = _tagged(NoteTag.PRELOADED_SKILLS, "source's preloaded skills", "note-old-preload")
    cluster_index = _tagged(NoteTag.MEMORY, "shared pool index", "note-cluster-index")
    inherited = [SystemMessage(content="sys"), old_id, old_mem, old_preload, cluster_index]

    cmd = await claim_node(
        AgentState(messages=list(inherited)),
        _runtime_with_fork_notes(rows, database_gate, _agent_memory_note),
        thread_config(tid),
    )

    assert cmd.goto == "before_turn"
    from agent.messages.guard import guarded_add_messages

    delta = update_messages(command_update(cmd))
    merged = guarded_add_messages(list(inherited), delta)
    assert [m.id for m in merged[: len(inherited)]] == [m.id for m in inherited]
    assert [m.content for m in merged[: len(inherited)]] == [m.content for m in inherited]
    tail = merged[len(inherited) :]
    # The plugin's `on_fork` notes come right behind the marker; the owner's own identity note,
    # which the Native owner prompt renders, closes the tail.
    assert [m.additional_kwargs.get("meiva_note_tag") for m in tail] == [
        "lifecycle_fork",
        "agent_memory",
        "agent_id",
    ]
    grafted_content: object = tail[1].content
    assert isinstance(grafted_content, str) and "source's memory" not in grafted_content


# auto-compact behavior is now implemented by the before_llm hook in agent/graph/hooks/compact.py,
# tests in agent/tests/test_compact.py's hook tests. This file only tests claim node
# itself (inbound dispatch + state replacement), no longer tests auto-compact.


# ────────────────────────────────────────────────────────────────────────
# mutmut gap-fix follow-up tests (an earlier PR → this PR)
# ────────────────────────────────────────────────────────────────────────
# Lock down actionable survived mutation cluster from baseline:
# - `_by_who`: 'self' literal case-sensitivity + return text
# - `_wait_for_batch`: empty batch retry loop + try/finally state machine rollback
# - `_claim_node_impl`: dispatch boundary conditions, container mode, multi-step continue
# - `claim_node`: outer wrapper does not swallow return + msg_count not skewed


# ───────────── _by_who unit tests (case-sensitive dispatch) ─────────────


# ───────────── _wait_for_batch state machine + retry loop ─────────────


# ───────────── _claim_node_impl: container mode (ops_db None) ─────────────


# ───────────── _claim_node_impl: multi-step continue (no batch, not halted) ─────────────


# ───────────── _claim_node_impl: dispatch details ─────────────


# ────────────────────────────────────────────────────────────────────────
# claim_agent_row_or_die_on_stale_schema — schema gate ahead of the row claim
# ────────────────────────────────────────────────────────────────────────
# Boot must verify the central DB schema matches this code BEFORE flipping the
# row directly to running. Gating first keeps a doomed child unclaimed.
