"""Audit-category events (append-only operation facts) and the status_change mirror."""

from __future__ import annotations

from typing import NotRequired, TypedDict

from base.events.vocabulary import EventSpec, audit_event, telemetry_audit_event

# Functional TypedDict: the producer writes the literal key ``"from"`` (a
# Python keyword, unusable in class-syntax TypedDict fields). The class-syntax
# ``from_`` spelling made the SQL-key derivation read ``attributes->>'from_'``
# — a key that never exists — while the producer wrote ``"from"`` (audit
# 2026-08-08 P2: the registry itself drifting). This form declares the real
# wire key so `_sql_keys`/`payload_keys` derive ``attributes->>'from'``.
StatusChange = TypedDict(
    "StatusChange",
    {
        "from": str,
        "to": str,
        # meiva:note
        # The corpse reaper's own verdict about the row it took (#5468): whether an ended lease
        # of that row still owed its handoff receipt, which separates a lost settle from an
        # ordinary crash. Absent on the transitions that do not ask the question. (This form is
        # functional because `from` is a keyword; the note still belongs here.)
        "unapplied_handoff_receipt": NotRequired[bool],
        # meiva:note
        # Why the system moved the row, when the move is not an agent's own admission or settle:
        # the corpse reaper writes ``"corpse_reaper"``.
        "reason": NotRequired[str],
        "admission_attempt_id": NotRequired[str],
        "runtime_owner": NotRequired[str],
        "runtime_generation": NotRequired[str],
        "write_lease_id": NotRequired[str],
        "write_lease_machine": NotRequired[str],
        "write_lease_harness": NotRequired[str],
        "write_lease_epoch": NotRequired[int | None],
        "write_lease_session_id": NotRequired[str | None],
        "runtime_activation_version": NotRequired[int],
    },
)


class ComputerAction(TypedDict):
    """`computer_action` payload — services/desktop/computer/mcp_daemon.py.

    One row per executed-or-refused desktop action. The daily quota reads
    exactly this event name (count by agent_id since local midnight), so the
    payload stays a plain bag: the counter branches on the event_name column,
    never on these keys.
    """

    action: str  # snapshot | click | type | key | scroll | window_info | session_info
    app: str | None  # frontmost window owner at action time, when known
    outcome: str  # ok | denied | error
    error: str | None  # denial/error reason; None on success
    coords: str | None  # compact "x,y" / "x,y,w,h" / key code — for audit replay
    path: str | None  # snapshot PNG path (snapshot actions only) — trace replay
    task_id: int | None  # originating task, when the call carried one
    target_host: NotRequired[str]


class ComputerSessionStart(TypedDict):
    """`computer_session_start` payload — services/desktop/computer/task_sessions.py.

    The envelope opening for a task's desktop actions: the first call carrying
    a task_id emits this; the matching end follows when the task goes idle.
    """

    task_id: int
    first_tool: str  # the tool of the first action in the session
    first_action_at: str  # ISO-8601 UTC


class ComputerSessionEnd(TypedDict):
    """`computer_session_end` payload — services/desktop/computer/task_sessions.py.

    The envelope closing: emitted lazily when a task_id sees no action for the
    idle threshold (outcome=idle_timeout), on the next audited call.
    """

    task_id: int
    action_count: int  # actions counted in the session, including the first
    first_action_at: str  # ISO-8601 UTC
    last_action_at: str  # ISO-8601 UTC
    outcome: str  # idle_timeout (explicit end is a phase-3 candidate)


class Spawn(TypedDict):
    """`spawn` payload (audit)."""

    machine: str
    fork_from: int | None
    fork_checkpoint: str | None


class AgentTransfer(TypedDict):
    # meiva:note
    # `transfer` payload — gateway/agents/transfer/router.py.
    from_machine: str
    to_machine: str
    files_transferred: int
    bytes_transferred: int
    killed_shell_sessions: list[int]


class RecordBindingRebound(TypedDict):
    binding_id: str
    epoch: int
    old_machine: str
    old_locator: str
    old_revision: int
    old_clone_floor_ref: str | None
    new_machine: str
    new_locator: str
    new_revision: int
    new_clone_floor_ref: str | None


class RecordBindingSplit(TypedDict):
    binding_id: str
    epoch: int
    old_machine: str
    old_locator: str
    old_revision: int
    old_source_identity: str
    old_clone_floor_ref: str | None
    old_complete_position: int
    old_ordinal: int
    old_anchor_digest: str
    old_seal_id: str
    archive_locator: str
    archive_sha256: str
    archive_cut: int
    archive_anchor_digest: str
    archive_seal_id: str
    new_binding_id: str
    new_machine: str
    new_locator: str
    new_cut: int
    new_anchor_digest: str
    seam_uuid: str
    pending_rows: int
    unavailable_rows: list[dict[str, object]]
    unavailable_approved_by: str | None
    unavailable_reason: str | None


class RecordRecoveryReanchored(TypedDict):
    binding_id: str
    old_position: int
    old_ordinal: int
    anchor_position: int
    new_position: int
    new_ordinal: int
    skipped_bytes: int
    unavailable_locators: int
    reason: str


class RecordRecoveryAmbiguousDigest(TypedDict):
    binding_id: str
    position: int
    ordinal: int
    anchor_digest: str
    reason: str


EVENTS: dict[str, EventSpec] = {
    "spawn": audit_event(
        "spawn",
        "new agent born",
        payload=Spawn,
        site='base/agents/birth/spawn.py:349 event_type = "fork" if ... else "spawn"',
    ),
    "fork": audit_event("fork", "agent forked from another"),
    "send_message": audit_event(
        "send_message",
        "message sent to an agent",
        site="base/agents/inbox/insert.py:44 inbound kind->event_type mapping value",
    ),
    "terminate": audit_event(
        "terminate", "agent terminated", site="base/agents/inbox/insert.py:46 same as above"
    ),
    "agent_release": audit_event(
        "agent_release",
        "agent resources released by explicit operator action",
    ),
    "restart": audit_event("restart", "agent restart initiated"),
    "interrupt": audit_event(
        "interrupt",
        "running turn interrupted",
        site="ops/lifecycle/delivery.py:deliver_interrupt",
    ),
    "resurrect": audit_event("resurrect", "terminated agent woken"),
    "transfer": audit_event(
        "transfer",
        "agent transferred to another machine",
        payload=AgentTransfer,
    ),
    "compact": audit_event("compact", "agent context compacted"),
    "circuit_breaker": audit_event(
        "circuit_breaker",
        "heartbeat circuit breaker opened — a permanent provider rejection stopped "
        "background model re-fires until the cause is corrected",
    ),
    "record_binding_rebound": audit_event(
        "record_binding_rebound",
        "operator redirected an active record binding to a verified local transcript",
        payload=RecordBindingRebound,
    ),
    "record_binding_split": audit_event(
        "record_binding_split",
        "operator sealed an original record and continued the epoch from a verified seam",
        payload=RecordBindingSplit,
    ),
    "record_recovery_reanchored": audit_event(
        "record_recovery_reanchored",
        "a committed record repair resumed at a verified line boundary",
        payload=RecordRecoveryReanchored,
        tier="anomaly",
    ),
    "record_recovery_ambiguous_digest": audit_event(
        "record_recovery_ambiguous_digest",
        "record recovery held its cut because the rewritten record contains an ambiguous row digest",
        payload=RecordRecoveryAmbiguousDigest,
        tier="anomaly",
    ),
    "status_change": telemetry_audit_event(
        "status_change",
        "agent status transition — both telemetry (loguru) and audit (audit_events) sides emit this name",
        payload=StatusChange,
    ),
    "exit": audit_event("exit", "agent process exited"),
    "label_change": audit_event("label_change", "agent label changed"),
    "skill_invoked": audit_event("skill_invoked", "skill invoked by an agent"),
    "computer_action": audit_event(
        "computer_action",
        "computer-use desktop action (executed or refused)",
        payload=ComputerAction,
    ),
    "env_write": audit_event(
        "env_write",
        "official .env config write (actor and keys; old/new values for "
        "non-sensitive fields stay in the local record; sensitive values never recorded)",
    ),
    "env_unauthorized_write": audit_event(
        "env_unauthorized_write",
        "out-of-band .env modification detected (no official write recorded)",
        tier="anomaly",
    ),
    "computer_session_start": audit_event(
        "computer_session_start",
        "computer-use task session opened (first action with a task_id)",
        payload=ComputerSessionStart,
    ),
    "computer_session_end": audit_event(
        "computer_session_end",
        "computer-use task session closed (idle timeout)",
        payload=ComputerSessionEnd,
    ),
}
