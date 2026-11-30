from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import LiteralString, NamedTuple, NoReturn, Protocol

from base.agents.incarnation.lifecycle_signals import AgentRestart, AgentTermination, SystemHalt
from meiva.files import workspace_base_for
from meiva.sdk_surface import attachment_transport, process_context
from meiva.sdk_surface import settings as _settings
from meiva.sdk_surface.pure.render.hidden import (
    HARNESS_HIDDEN_SELF_MEMBERS as HARNESS_HIDDEN_SELF_MEMBERS,
)
from meiva.sdk_surface.validation import coerce_str, coerce_typed
from meiva.self import lifecycle_plans, plans, restart_plans

HARNESS_SELF_MEMBERS: tuple[str, ...] = (
    "AGENT_ID",
    "MACHINE_SPEC",
    "MachineSpec",
    "pause_heartbeat",
    "restart",
    "terminate",
)

# Deliberately NOT in __all_for_meiva__ (importable, but out of the rendered SDK
# docs): AgentRestart / AgentTermination are framework control-flow exceptions
# raised on the success path of restart() / terminate() — the agent never
# catches them; InvalidConfigOverlay is a rare outcome whose traceback
# explains itself when one fires.
__all_for_meiva__ = [
    "AGENT_ID",
    "MACHINE_SPEC",
    "MachineSpec",
    "attach",
    "compact",
    "pause_heartbeat",
    "restart",
    "set_label",
    "terminate",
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


class MachineSpec(NamedTuple):
    """Identity of a machine.

    Fields:
        name: the machine's name.
        description: free prose about what the machine is for; empty if unset.
    """

    name: str
    description: str


MACHINE_SPEC: MachineSpec
"""The machine from the bound context; no context is an error."""


def __getattr__(name: str) -> object:
    if name == "AGENT_ID":
        # Re-export the framework-internal identity as a plain int (the None
        # placeholder before bootstrap). `meiva.help(meiva.self)` still documents
        # the name from the AnnAssign + PEP 224 docstring above — a bare value
        # routes through the doc-carrying constant renderer there.
        import meiva.sdk_surface.agent_identity
        from meiva.self.harness import ensure_identity

        ensure_identity()
        return meiva.sdk_surface.agent_identity.agent_id()
    if name == "MACHINE_SPEC":
        machine = process_context.current_context().require_machine()
        return MachineSpec(machine.name(), machine.description() or "")
    if name == "InvalidConfigOverlay":
        from base.packages.plugins.plugin_errors import InvalidConfigOverlay

        return InvalidConfigOverlay
    raise AttributeError(f"module 'meiva.self' has no attribute {name!r}")


# `InvalidConfigOverlay` is lazily bound via module __getattr__ —
# any eager `from base.packages.plugins.config_registration import ...` in meiva.self triggers
# agent.__init__ → agent.preparation.prompt._base_prompt calling `meiva.help(...)`
# which reverse-accesses an meiva attribute, while meiva.__init__ is still
# running line 91 `import meiva.self` and meiva.help isn't registered yet →
# AttributeError. Lazy makes this import chain only resolve when the
# caller actually accesses InvalidConfigOverlay.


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

    Peers find you by this label through `meiva.agents.get_neighbors`, and the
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
    """Best-effort wake for a self-inserted inbound (restart / terminate / compact), over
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


def restart(message: str, *, config_overlay: dict[str, object] | None = None) -> str:
    """Restart yourself under the same identity, preserving your conversation.

    `message` is a mandatory, non-blank natural language explanation of why you restarted.
    `config_overlay` is a flat `{field_name: value}` mapping merged into your
    persistent per-agent settings. Its `harness` key switches the runtime that runs you
    ("meiva", "claude_code", "codex" or "antigravity"); a switch also needs an explicit
    `llm_model` for the new runtime. Invalid input raises before anything is recorded.

    A harness switch shares no conversation: the new runtime cannot see anything said or
    done before the switch, so `message` is the only handoff. Put the handoff in it; if it
    is long, write it to a file first and point to that path in the message.

    On the native runtime this call ends the current execution; finish required work
    before calling it. On an external runtime the restart is recorded and applied after
    your current turn ends, never during it: the call returns a receipt (print it), you
    finish your work and end the turn, and your next turn starts with a note carrying
    your message. A second restart while one is waiting raises."""
    message = coerce_str(message, "message")
    if not message.strip():
        raise ValueError("message must not be blank")
    config_overlay = coerce_typed(config_overlay, "config_overlay", dict, allow_none=True)
    from meiva.sdk_surface import agent_identity

    route = restart_plans.restart_route(
        current_harness=agent_identity.process_harness_name(), overlay=config_overlay
    )
    config_overlay = route.overlay
    if route.deferred:
        return _restart_at_turn_end(message, route)
    agent_identity.assert_self_action("restart")
    stored: Mapping[str, object] | None = None
    if config_overlay:
        from meiva.sdk_surface.installation import installed

        installation = installed()
        prepared = lifecycle_plans.restart_overlay(
            config_overlay,
            configs=None if installation is None else installation.configs,
            catalog=_settings.model_catalog(),
            home=process_context.current_context().require_meiva_home(),
        )
        stored = prepared.overlay
        # Settle a withdrawn llm_model before it is stored (task #4306): the
        # rewrite is reported in this agent's own log — the spawner-visible
        # receipt for the self-restart path.
        if prepared.receipt is not None:
            from loguru import logger

            logger.warning(
                "restart config_overlay llm_model {requested!r} is withdrawn; "
                "storing the registered fallback {resolved!r} — update the "
                "template (task #4306)",
                event="restart_config_normalized",
                requested=prepared.receipt[0],
                resolved=prepared.receipt[1],
            )

    agent_id = agent_identity.require_agent_id()
    with process_context.current_context().sql.cursor() as cur, cur.connection.transaction():
        cur.execute("SET TRANSACTION READ WRITE")
        cur.execute("SELECT harness FROM agents_meta WHERE id = %s", (agent_id,))
        refused = restart_plans.stored_native_restart_refusal(cur.fetchone())
        if refused is not None:
            raise RuntimeError(refused)
        if stored:
            from base.agents.model.restart_config import validate_restart_model_config

            validate_restart_model_config(
                cur,
                agent_id,
                stored,
                catalog=_settings.model_catalog(),
                default_model=_settings.agent_setting("llm_model"),
            )
        _run(cur, plans.restart_statements(agent_id, message, stored))
    _publish_self_inbound_wake()
    raise AgentRestart


# meiva:note
# The restart that waits for the turn boundary: the gateway validates it as it validates any
# restart and the agent's home records it as a pending command (`ops/lifecycle/deferred_restart.py`),
# so a refusal reaches the caller here. A native agent then ends its execution (the claim takes
# the command at once); an agent on an external harness gets the receipt as the call's result and
# ends its turn itself, because the harness CLI owns that turn and nothing here may stop it.
# An attached controller skips the identity check the way `terminate` does: its identity is the
# borrowed one. A plain refusal of the gateway (an unknown or unlaunchable harness, a missing
# model) carries its reason only in the response body, so it is read out of it for the caller.
def _restart_at_turn_end(message: str, route: restart_plans.RestartRoute) -> str:
    import httpx

    from meiva import gateway_client
    from meiva.sdk_surface import agent_identity

    ctx = process_context.ambient_context()
    if not lifecycle_plans.is_attached_controller(None if ctx is None else ctx.identity):
        agent_identity.assert_self_action("restart")
    agent_id = agent_identity.require_agent_id()
    try:
        status = gateway_client.restart(
            agent_id,
            message=message,
            config_overlay=route.overlay,
            source=f"agent:{agent_id}",
            at_turn_end=True,
        )
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(
            restart_plans.restart_refusal(exc.response.status_code, exc.response.text)
        ) from exc
    if status != "enqueued":
        raise RuntimeError(f"the restart was not recorded: the gateway answered {status!r}")
    if agent_identity.process_harness_name() == "meiva":
        raise AgentRestart
    return restart_plans.deferred_restart_receipt(route)


def terminate(message: str | None = None) -> NoReturn:
    """Stop yourself and end the current execution; your conversation is preserved.

    When `message` is provided, it is recorded on your own termination marker and
    audit trail, and delivered to your nearest living ancestor (if any) as an
    `agent_terminated` system note so your parent learns your final outcome.

    A new message, including one from background work, can wake you again. Stop
    background work that should no longer wake you before calling this."""
    message = coerce_str(message, "message", allow_none=True)
    from meiva.sdk_surface import agent_identity

    ctx = process_context.ambient_context()
    is_attached = lifecycle_plans.is_attached_controller(None if ctx is None else ctx.identity)
    if not is_attached:
        agent_identity.assert_self_action("terminate")
    target_id = agent_identity.require_agent_id()
    with process_context.current_context().sql.cursor() as cur:
        _run(cur, (plans.terminate_statement(target_id, message),))
    _publish_self_inbound_wake()
    if is_attached:
        raise SystemExit(0)
    raise AgentTermination


def pause_heartbeat(duration: float) -> None:
    """Suppress idle heartbeat check-ins for the next `duration` seconds.

    Only the heartbeat is suppressed; real wake-ups still reach you. A later
    call replaces the window. For a known wait, prefer the longest window that
    fits it.

    Args:
        duration: seconds, at most the configured heartbeat pause limit (default
            86400 = 24 hours; per-agent override via
            meiva.self.restart(config_overlay=...)).
    """
    duration = coerce_typed(duration, "duration", (int, float))
    from meiva.sdk_surface import agent_identity

    agent_id = agent_identity.require_agent_id()
    ctx = process_context.current_context()
    seconds = plans.pause_duration(duration, _settings.agent_setting("heartbeat_pause_max_seconds"))
    with ctx.sql.cursor() as cur:
        _run(cur, plans.heartbeat_pause_statements(agent_id, seconds))
        from base.telemetry import emit

        emit(
            "telemetry",
            "heartbeat_paused",
            level="info",
            agent_id=agent_id,
            attributes=dict(lifecycle_plans.heartbeat_pause_attributes(seconds)),
            machine_reader=None if ctx.machine is None else ctx.machine.name,
            producer=ctx.clients.event_producer(),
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
    # live-events stacks into every exec child (startup-path laziness, task #3816).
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
