"""Packing of pending attachments into one HumanMessage.

Two call sites share the pack:

- the exec node (`meiva_harness/agent/graph/exec/node.py`) drains the attachments registered
  during the just-finished ``execute_code`` call **immediately**, so the media
  message lands right after the exec-output ToolMessage in the same turn and
  the model can use the files on its very next step;
- the claim node keeps a fallback drain for edge paths that skip the exec
  update (a compaction, a crashed exec), appending at the turn boundary as
  before.
"""

from __future__ import annotations

from datetime import datetime
from typing import TypedDict

from langchain_core.messages import HumanMessage

from meiva_harness.agent.messages import attach_message
from meiva_harness.agent.state import AttachState, BaseAgentState
from meiva_harness.context.turn.run import HarnessContext
from meiva_harness.lm.attach.files import pack_attachments
from meiva_harness.lm.attach.packing import AttachEntry
from meiva_harness.lm.catalog import ModelCatalog, require_model_catalog


def build_attach_message(
    pending: AttachState,
    model: str,
    *,
    catalog: ModelCatalog,
    created_at: datetime,
) -> HumanMessage | None:
    """Pack one attach message from pending attachments, or None when empty.

    The message's content blocks are interleaved per file — a leading notice
    text block, then each file's caption line directly before its media block
    (delivered or skipped).
    """
    if not pending.pending:
        return None
    entries = [AttachEntry(path=entry.path, label=entry.label) for entry in pending.pending]
    pack = pack_attachments(model, entries, catalog=catalog)
    if pack is None:
        return None
    return attach_message(blocks=pack.blocks, text=pack.text, created_at=created_at)


# meiva:note
# The state update the claim node applies when it drains attachments at a turn boundary: the packed
# attach message and the emptied attach channel. A TypedDict, so `Command(update=...)` takes it as
# a dict and its readers index typed values.
class AttachDrainUpdate(TypedDict):
    messages: list[HumanMessage]
    attach: AttachState


def build_attach_drain(state: BaseAgentState, ctx: HarnessContext) -> AttachDrainUpdate | None:
    """Build a tail-message update for files pending at a completed turn boundary.

    Fallback path only: the exec node normally drains attachments in its own
    update (see module docstring); this survives edge paths where the exec
    update never ran (a compaction / crashed exec).
    """
    model = getattr(ctx.llm, "model_name", None) or ctx.require_agent().brain.llm_model
    message = build_attach_message(
        state.attach,
        model,
        catalog=require_model_catalog(ctx.require_catalog()),
        created_at=ctx.require_clock().now(),
    )
    if message is None:
        return None
    return {"messages": [message], "attach": AttachState()}
