from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, NamedTuple, NoReturn
from uuid import UUID

from base.api_contracts.conversation.timeline.timeline_v4 import TimelinePageV4
from base.api_contracts.host.capabilities.host_capability_wire.agents.self import (
    ReadSelfTimeline,
    RestartSelf,
)
from base.api_contracts.runtime.execution.lifecycle_signals import SystemHalt
from base.host.boundary.arguments import coerce_str
from meiva.files import workspace_base_for
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.operations.attachments import attachment_transport
from meiva.sdk_surface.operations.attachments.attachment_transport import host_client
from meiva.self import lifecycle_plans

__all_for_meiva__ = [
    "AGENT_ID",
    "ALIAS",
    "MACHINE_SPEC",
    "MachineSpec",
    "WORKSPACE",
    "attach",
    "claim_alias",
    "compact",
    "restart",
    "timeline",
]

# AGENT_ID is the agent-facing read of this process's identity. The canonical
# slot lives framework-internally in `meiva.sdk_surface.context.process.agent_identity` (set once by the bootstrap at
# process startup); this is a re-export served by the module `__getattr__`
# below, NOT a stored attribute — so the kernel never reaches through this
# disable-able `meiva.self` module to learn who it is, and `MEIVA_SDK_DISABLE` can
# remove the whole `self` namespace without stripping the identity.
#
# Annotation-only (no value binding) keeps the name out of the module dict so
# every `meiva.self.AGENT_ID` access routes to `__getattr__`.
AGENT_ID: Annotated[UUID, "Your agent id, a UUID."]
ALIAS: Annotated[
    int | None,
    "Your alias, the small number people use to name you, or `None`. Never an identifier.",
]


class MachineSpec(NamedTuple):
    """Identity of a machine.

    Fields:
        name: the machine's name.
        description: free prose about what the machine is for; empty if unset.
    """

    name: str
    description: str


MACHINE_SPEC: Annotated[MachineSpec, "Name and description of the machine you are running on."]
WORKSPACE: Annotated[Path, "Your canonical workspace directory (`$MEIVA_HOME/workspaces/<uuid>`)."]


def __getattr__(name: str) -> object:
    if name in {"AGENT_ID", "ALIAS"}:
        host = host_client()
        if name == "ALIAS":
            return None if host is None else host.identity().alias
        if host is not None:
            return host.identity().agent
        from meiva.sdk_surface.context.process import agent_identity

        return agent_identity.agent_id()
    if name == "WORKSPACE":
        from meiva.sdk_surface.context.process import agent_identity

        workspace = agent_identity.local_workspace()
        if workspace is None:
            raise AttributeError("meiva.self.WORKSPACE needs an established local agent workspace")
        return workspace
    if name == "MACHINE_SPEC":
        host_identity = process_context.current_context().require_host_identity()
        return MachineSpec(host_identity.name(), host_identity.description() or "")
    raise AttributeError(f"module 'meiva.self' has no attribute {name!r}")


# meiva:note
# Refuse `action` when this process does not run under the Meiva Harness: the bound context names
# another harness, or it is a tool process of an external one, which binds no context. The
# decision is `identity_plan.meiva_harness_refusal`.
def _assert_meiva_harness_self_action(action: str) -> None:
    from meiva.sdk_surface.context.installation.failure import raise_load_failure
    from meiva.sdk_surface.context.process.model.identity_plan import meiva_harness_refusal

    ctx = process_context.ambient_context()
    harness: str | None
    if ctx is not None:
        harness = ctx.harness.value
    elif attachment_transport.is_external_tool_process():
        harness = None
    else:
        raise_load_failure()
        harness = "meiva"
    refused = meiva_harness_refusal(harness, action)
    if refused is not None:
        raise RuntimeError(refused)


def claim_alias() -> int:
    """Return your alias, the small number people use to name you.

    An agent shown to the user has one already. A hidden agent has none until it calls this.
    Every machine of the fleet has to agree on it; this raises while one does not answer.
    """
    host = host_client()
    if host is None:
        raise RuntimeError("Claiming an alias requires a local Agent Host SDK")
    return host.claim_alias()


def restart(message: str, *, config_overlay: Mapping[str, object]) -> str:
    """Queue a harness switch for the end of your current turn.

    Pass `harness`, `llm_model` and optionally `reasoning_effort` in
    `config_overlay`. Write `message` like a compact summary for your successor:
    goal, current state, decisions and why, completed work and next steps,
    and relevant files and IDs. End the turn to apply the switch. MMHR delivers
    the letter verbatim up to 64 KiB of UTF-8, followed by its system note.
    """
    host = host_client()
    if host is None:
        raise RuntimeError("Harness restart requires a local Agent Host SDK")
    request = RestartSelf.model_validate_json(
        json.dumps({"message": message, "config_overlay": dict(config_overlay)})
    )
    host.restart_self(request)
    return "Harness switch queued. End the current turn to apply it."


def attach(path: str | Path, *, label: str | None = None) -> None:
    """Look at any local media file yourself: it enters your own context natively.

    Works for user uploads, screenshots, downloaded or generated images and any
    other file on disk. The file is read when the current execute_code call
    finishes and appears right after its result, so you see it at your next step
    in the same turn; keep it in place until then. It stays in the conversation
    and costs context at every later step; use `meiva.understand` instead when a
    text answer about the file is enough. A file whose modality your model cannot
    receive (e.g. video on an image-only model) is rejected with an error naming
    the allowed set. Attach at most 8 files and 48 MiB per turn, with a 20 MiB
    limit per file. Raises an error outside an agent turn.
    """
    _assert_meiva_harness_self_action("attach")
    context = process_context.current_context()
    attachment_transport.register(
        path,
        label=label,
        base=workspace_base_for(context),
        user_home=context.require_user_home(),
    )


def compact(summary: str) -> NoReturn:
    """Replace the messages in your current context with `summary` and end execution.
    The summary becomes your working record of the earlier conversation. If an
    archived-history note is provided, use its file to recover omitted details.

    First persist durable state: your personal memory (`memory/` in your
    workspace) and the shared pool (`meiva.memory`; facts other agents need). Then
    write `summary`: a first-person record of this conversation round, every
    section filled, "(none)" only when empty.

    Sections: Requests / Progress / In flight / Dead ends / Pitfalls /
    Verbatim tail (exclude the compaction request that triggered this).

    Built-in Meiva harness only. On an external CLI harness this raises
    `RuntimeError`: the CLI owns its own context and cannot accept a
    caller-authored summary; use the `/compact` composer command, which calls
    the harness's own compaction.
    """
    summary = coerce_str(summary, "summary")
    if not summary.strip():
        raise ValueError("meiva.self.compact() needs a summary: it replaces your whole history")
    from meiva.sdk_surface.context.process import agent_identity

    _assert_meiva_harness_self_action("compact")
    agent_identity.assert_self_action("compact")
    from base import telemetry
    from base.api_contracts.host.capabilities.agent.caller_identity import caller_payload

    notice = lifecycle_plans.compact_notice(summary)
    telemetry.emit(
        "audit",
        "compact",
        agent_id=agent_identity.agent_id(),
        source="self",
        attributes=caller_payload("self", dict(notice.audit_payload)),
    )
    raise SystemHalt(summary)


def timeline(
    *, before_seq: str | None = None, after_seq: str | None = None, limit: int = 16
) -> TimelinePageV4:
    """Read your flat Timeline v4 page ordered by monotonic `seq`.

    Pass `next_before_seq` as `before_seq` to page backward or `next_after_seq`
    as `after_seq` to page forward.
    """
    host = host_client()
    if host is None:
        raise RuntimeError("Timeline access requires an Agent Host SDK session")
    return host.self_timeline(
        ReadSelfTimeline(before_seq=before_seq, after_seq=after_seq, limit=limit)
    )
