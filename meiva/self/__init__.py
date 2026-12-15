from __future__ import annotations

from pathlib import Path
from typing import LiteralString, NamedTuple, NoReturn, Protocol
from uuid import UUID

from base.agents.incarnation.lifecycle_signals import SystemHalt
from meiva.files import workspace_base_for
from meiva.sdk_surface import attachment_transport, process_context
from meiva.sdk_surface import settings as _settings
from meiva.sdk_surface.pure.render.hidden import (
    HARNESS_HIDDEN_SELF_MEMBERS as HARNESS_HIDDEN_SELF_MEMBERS,
)
from meiva.sdk_surface.validation import coerce_str
from meiva.self import lifecycle_plans, plans

HARNESS_SELF_MEMBERS: tuple[str, ...] = (
    "AGENT_ID",
    "MACHINE_SPEC",
    "MachineSpec",
)

__all_for_meiva__ = [
    "AGENT_ID",
    "AGENT_UUID",
    "MACHINE_SPEC",
    "MachineSpec",
    "attach",
    "compact",
    "set_label",
]

# AGENT_ID is the agent-facing read of this process's identity. The canonical
# slot lives framework-internally in `meiva.sdk_surface.agent_identity` (set once by the bootstrap at
# process startup); this is a re-export served by the module `__getattr__`
# below, NOT a stored attribute — so the kernel never reaches through this
# disable-able `meiva.self` module to learn who it is, and `MEIVA_SDK_DISABLE` can
# remove the whole `self` namespace without stripping the identity.
#
# Annotation-only (no value binding) keeps the name out of the module dict so
# every `meiva.self.AGENT_ID` access routes to `__getattr__`.
AGENT_ID: int
AGENT_UUID: UUID | None
"""Agent UUID verified for a tool process launched by a Node owner."""


class MachineSpec(NamedTuple):
    """Identity of a machine.

    Fields:
        name: the machine's name.
        description: free prose about what the machine is for; empty if unset.
    """

    name: str
    description: str


MACHINE_SPEC: MachineSpec
"""Name and description of the machine you are running on."""


def __getattr__(name: str) -> object:
    if name == "AGENT_ID":
        owner = attachment_transport.node_owner_client()
        if owner is not None:
            alias = owner.identity().alias
            if alias is None:
                raise ValueError("This Node Agent has no verified legacy number; use AGENT_UUID")
            return alias
        # Re-export the framework-internal identity as a plain int (the None
        # placeholder before bootstrap). `meiva.help(meiva.self)` still documents
        # the name from the AnnAssign + PEP 224 docstring above — a bare value
        # routes through the doc-carrying constant renderer there.
        import meiva.sdk_surface.agent_identity
        from meiva.self.harness import ensure_identity

        ensure_identity()
        return meiva.sdk_surface.agent_identity.agent_id()
    if name == "AGENT_UUID":
        owner = attachment_transport.node_owner_client()
        return None if owner is None else owner.identity().agent
    if name == "MACHINE_SPEC":
        machine = process_context.current_context().require_machine()
        return MachineSpec(machine.name(), machine.description() or "")
    raise AttributeError(f"module 'meiva.self' has no attribute {name!r}")


class _Cursor(Protocol):
    def execute(self, query: LiteralString, params: tuple[object, ...] = ..., /) -> object: ...

    def fetchone(self) -> tuple[object, ...] | None: ...


# meiva:note
# Refuse `action` when the harness this process runs under is not the native one, judged on the
# bound context, then on an attached capture's registration and, once `cur` is given, on the
# harness stored for the agent. The decision is `lifecycle_plans`; this reads the three places.
def _assert_native_self_action(action: str, cur: _Cursor | None = None) -> None:
    from meiva.sdk_surface import agent_identity, sdk_disable

    ctx = process_context.ambient_context()
    if ctx is None:
        sdk_disable.raise_load_failure()
    capture = None if ctx is None else ctx.sdk_capture
    refused = lifecycle_plans.harness_refusal(
        action,
        lifecycle_plans.HarnessFacts(
            context_harness="meiva" if ctx is None else ctx.harness.value,
            capture_attached=getattr(capture, "handle", None) is not None,
            capture_registered_harness=getattr(
                getattr(capture, "_registration", None), "harness", None
            ),
        ),
    )
    if refused is None and cur is not None:
        agent_id = agent_identity.agent_id()
        if agent_id is not None:
            cur.execute("SELECT harness FROM agents_meta WHERE id = %s", (agent_id,))
            refused = lifecycle_plans.stored_harness_refusal(action, cur.fetchone())
    if refused is not None:
        raise RuntimeError(refused)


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
    _assert_native_self_action("attach")
    context = process_context.current_context()
    attachment_transport.register(
        path,
        label=label,
        base=workspace_base_for(context),
        user_home=context.require_user_home(),
    )


def set_label(text: str) -> None:
    """Set your role label: a stable name for what you own, not a task summary.

    Peers find you by this label with `meiva.agents.list_agents(query=...)`. The
    label is stated in your own agent-ID context note whenever a context window
    is established. Keep it stable (a role such as "health steward"; a task name
    is a fair label for an ephemeral worker) and put current status in your
    replies. A label you set is never replaced automatically; call again to
    change it, or pass an empty string to clear it.
    """
    text = coerce_str(text, "text", allow_none=True)
    from meiva import gateway_client
    from meiva.sdk_surface import agent_identity

    gateway_client.patch_label(agent_identity.require_agent_id(), text or "", source="self")


def _publish_self_inbound_wake() -> None:
    """Best-effort wake for a self-inserted inbound (restart / compact), over
    the agent's own SDK redis handle (`meiva.context.redis`); see `meiva.self.wake`."""
    from meiva.sdk_surface import agent_identity
    from meiva.self import wake

    wake.publish_inbound_wake(
        process_context.current_context().redis,
        agent_identity.require_agent_id(),
        events_channel=_settings.settings.data_plane.events_channel,
    )


def _run(cur: _Cursor, statements: tuple[plans.SqlStatement, ...]) -> None:
    for statement in statements:
        cur.execute(statement.sql, statement.params)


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
    """
    summary = coerce_str(summary, "summary")
    from meiva.sdk_surface import agent_identity

    _assert_native_self_action("compact")
    agent_identity.assert_self_action("compact")
    from base.telemetry import emit_prepared
    from base.telemetry.audit_events import prepare_event_log, record_audit

    # meiva:note
    # Taken before the commit: a context without an event bus fails here, not after the summary
    # is durable and the wake + SystemHalt below have been skipped.
    bus = _settings.bus()
    notice = lifecycle_plans.compact_notice(summary)
    # The inbound and its audit fact commit together.
    ctx = process_context.current_context()
    db = ctx.sql
    with db.transaction(), db.cursor() as cur:
        _assert_native_self_action("compact", cur)
        _run(cur, (plans.compact_statement(agent_identity.require_agent_id(), summary),))
        compact_event = record_audit(
            cur.connection,
            prepare_event_log(
                event_type="compact",
                agent_id=agent_identity.agent_id(),
                source="self",
                payload=dict(notice.audit_payload),
            ),
        )
    emit_prepared(compact_event, producer=ctx.clients.event_producer())
    # Best-effort: a publish failure must not stop the wake + SystemHalt below.
    # The durable compact_summary inbound is already committed; if this live-UI
    # event is lost the frontend recovers on its next fetch. Routed through the
    # never-raise primitive so redis can never interrupt this lifecycle exit.
    # Imported here, not at module scope: `import meiva` must not pull the redis /
    # live-events stacks into every exec child (startup-path laziness, an earlier task).
    from base.events.live.projection import CompactRequest

    bus.publish_best_effort_sync(
        CompactRequest(
            agent_id=agent_identity.require_agent_id(),
            content=notice.request_content,
        ).model_dump_json(),
        context="compact_request",
    )
    # Also wake the claim node via Redis pub/sub (redundant for same-process
    # but ensures cross-process scenarios also receive the wake).
    _publish_self_inbound_wake()
    raise SystemHalt
