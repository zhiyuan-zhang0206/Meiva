# meiva:note
# Agent control CLI: message delivery, turn control and resource release.
#
# Every verb is a thin client over the gateway's /api/agents surface, and takes the
# `GatewayAccess` its handler built from the invocation's configuration.

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import httpx
from pydantic import BaseModel

from base.agents.messages.delivery.retry import retryable_response
from base.agents.messages.envelope import validate_source
from base.agents.recovery.breaker import HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS
from base.api_contracts.idempotency import keyed_headers, scoped_chat_message_key
from base.cluster.machine import GatewayAccess, gateway_api_base, gateway_auth_headers
from base.host.net import http_dial
from base.host.net.resilience import ExponentialBackoff, Policy, retry
from base.host.net.transport_errors import RETRYABLE_NETWORK_ERRORS
from cli.boundary.json_body import loads, response_object
from ops.rpc_schemas import (
    CompactAgentResponse,
    InterruptAgentResponse,
    ReleaseAgentResponse,
    TransferAgentResponse,
)
from ops.rpc_schemas.transfer import HISTORY_PART_BYTES, HISTORY_TRANSFER_BYTES

_TIMEOUT_S = 15.0
_TRANSFER_TIMEOUT_S = 120.0


# meiva:note
# A provenance requirement failed; the CLI reports it instead of a traceback.
#
# Raised where an explicit ``--source`` value is missing on a requiring verb or is
# malformed. Per-command CLI handlers catch it, print the message, and exit 2; the command
# layer itself keeps raising so callers and tests see one honest contract.
class ProvenanceError(ValueError):
    pass


# meiva:note
# Validate one explicit source value (the CLI parse layer runs first).
def _validated_source_arg(source: str) -> str:
    try:
        validate_source(source)
    except ValueError as exc:
        raise ProvenanceError(str(exc)) from exc
    return source


# meiva:note
# Explicit provenance only: the environment never supplies or vetoes it.
#
# User ruling 2026-09-20: CLI parameters are explicit; the opt-in MEIVA_CALLER_IDENTITY
# profile (still consumed by SDK-side stamping, see
# ``meiva.sdk_surface.agent_identity.require_actor``) no longer compensates an omitted
# ``--source``.
def _explicit_caller(source: str | None) -> dict[str, str]:
    if source is None:
        return {}
    return {"source": _validated_source_arg(source)}


# meiva:note
# The small subset rendered by ``meiva agents ls``.
class _AgentListItem(BaseModel):
    display_to_user: bool = True
    agent_id: int
    status: str
    machine: str
    label: str | None
    permanent_reject_streak: int = 0
    last_permanent_reject_reason: str | None = None

    def halt_marker(self) -> str:
        if self.permanent_reject_streak < HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS:
            return ""
        reason = self.last_permanent_reject_reason or "unrecorded reason"
        return f"[halted: {' '.join(reason.split())}]"


# meiva:note
# One page of the agent directory and the cursor for the next one.
class _AgentPage(BaseModel):
    agents: list[_AgentListItem]
    next_cursor: int | None


class _VisibilityAnswer(BaseModel):
    display_to_user: bool
    supported: bool


def cmd_agents_visibility(access: GatewayAccess, agent_id: int, *, visible: bool) -> int:
    response = http_dial.patch(
        _api(access, f"agents/{agent_id}/visibility"),
        json={"display_to_user": visible},
        timeout=_TIMEOUT_S,
        headers=gateway_auth_headers(access),
    )
    response.raise_for_status()
    answer = _VisibilityAnswer.model_validate_json(response.content)
    print(f"agent {agent_id} display_to_user: {str(answer.display_to_user).lower()}")
    return 0


def cmd_agents_release(
    access: GatewayAccess,
    agent_id: int,
    *,
    hide: bool,
    message: str | None,
    source: str | None,
) -> int:
    response = http_dial.post(
        _api(access, f"agents/{agent_id}/release"),
        json={**_explicit_caller(source), "hide": hide, "message": message},
        timeout=_TIMEOUT_S,
        headers=gateway_auth_headers(access),
    )
    response.raise_for_status()
    answer = ReleaseAgentResponse.model_validate_json(response.content)
    print(
        f"agent {agent_id}: {answer.status}, "
        f"closed {len(answer.killed_shell_ids)} shells, "
        f"cancelled {len(answer.cancelled_schedule_ids)} schedules"
    )
    return 0


def _api(access: GatewayAccess, path: str) -> str:
    return f"{gateway_api_base(access.gateway_url)}/api/{path}"


# meiva:note
# Render one agent directory page and its continuation cursor.
def cmd_agents_ls(
    access: GatewayAccess,
    *,
    display_to_user: bool | None = None,
    query: str = "",
    before_id: int | None = None,
    limit: int = 100,
) -> int:
    params: dict[str, str | int | bool] = {"query": query, "limit": limit}
    if display_to_user is not None:
        params["display_to_user"] = display_to_user
    if before_id is not None:
        params["before_id"] = before_id
    resp = http_dial.get(
        _api(access, "agents"),
        params=params,
        timeout=_TIMEOUT_S,
        headers=gateway_auth_headers(access),
    )
    resp.raise_for_status()
    page = _AgentPage.model_validate_json(resp.content)
    rows = page.agents

    if not rows:
        print("(no agents)")
        return 0

    id_w = max(len("id"), *(len(str(r.agent_id)) for r in rows))
    status_w = max(len("status"), *(len(r.status) for r in rows))
    machine_w = max(len("machine"), *(len(r.machine) for r in rows))
    visibility_header = "display_to_user"
    print(
        f"{'id'.rjust(id_w)}  {'status'.ljust(status_w)}  {'machine'.ljust(machine_w)}  "
        f"{visibility_header}  label"
    )
    for r in rows:
        tail = " ".join(part for part in (r.label or "", r.halt_marker()) if part)
        print(
            f"{str(r.agent_id).rjust(id_w)}  {r.status.ljust(status_w)}  "
            f"{r.machine.ljust(machine_w)}  "
            f"{str(r.display_to_user).lower().ljust(len(visibility_header))}  {tail}"
        )
    if page.next_cursor is not None:
        print(f"(more agents: repeat with --before-id {page.next_cursor})")
    return 0


# meiva:note
# How much of a --tail-file is appended to the message: its last _TAIL_LINES lines, read
# from at most the last _TAIL_BYTES bytes (decoded with errors="replace" so a mid-character
# cut cannot break the POST). Fixed — a caller who needs more reads the file itself.
_TAIL_LINES = 3
_TAIL_BYTES = 2048


_SEND_SOURCE_GUIDE = (
    "send requires --source (explicit provenance); nothing was sent.\n"
    "  --source user                  send as the user (the human operator)\n"
    "  --source external_agent:NAME[:INSTANCE]\n"
    "                                 send as the external agent NAME (e.g. claude_code),\n"
    "                                 distinct from the user (self-asserted, not authenticated)\n"
    "  --source shell:N | watcher:N   a machine notice (N = the producing session id)\n"
    "  --source schedule:N            a gateway schedule\n"
    "See `meiva agents send --help` for the full source set."
)


# meiva:note
# The send path's provenance: explicit only, never environment-compensated.
#
# The CLI enforces `--source` at the argparse layer; this guard covers programmatic callers
# — no path may send without an explicit, valid source (user ruling 2026-09-20: explicit
# parameters only).
def _explicit_send_source(source: str | None) -> str:
    if source is None:
        raise ProvenanceError(_SEND_SOURCE_GUIDE)
    return _validated_source_arg(source)


# meiva:note
# What the gateway answered to a send: the target's status, and whether this call
# delivered anything at all.
@dataclass(frozen=True)
class SendReceipt:
    status: str
    inbound_id: int | None = None
    duplicate: bool = False


# meiva:note
# The gateway's answer to a send, as far as the receipt reads it.
class _SendAnswer(BaseModel):
    status: str | None = None
    inbound_id: int | None = None
    duplicate: bool = False


# meiva:note
# Send chat with explicit provenance, optional output tail and finite retries.
#
# A call retries transient transport and known transient HTTP responses with one idempotency
# key. Final errors are exposed. Normal delivery can wake an idle target on its home
# machine. No sender journal or later background delivery is created. argparse enforces
# --source for the CLI; the guard covers programmatic callers.
#
# A caller-supplied --client-message-id replaces the freshly minted key, narrowed to this
# sender and target: repeating it reports the original delivery instead of sending again,
# and another sender choosing the same text gets its own message.
def cmd_agents_send(
    access: GatewayAccess,
    agent_id: int,
    content: str,
    source: str | None,
    tail_file: str | None = None,
    *,
    completion: bool = False,
    idempotency_key: str,
    client_message_id: str | None = None,
) -> int:
    source = _explicit_send_source(source)
    if client_message_id is not None:
        idempotency_key = scoped_chat_message_key(source, agent_id, client_message_id)
    receipt = send_agent_message(
        access,
        agent_id,
        content,
        source=source,
        tail_file=tail_file,
        completion=completion,
        idempotency_key=idempotency_key,
    )
    print(f"  ✓ agent {agent_id} send: {_send_outcome(receipt)}")
    return 0


# meiva:note
# One line saying what the send did. A repeat says so plainly: the caller asked for a
# message to exist once and it already does, which is not the same as a second delivery.
def _send_outcome(receipt: SendReceipt) -> str:
    if receipt.duplicate:
        return f"duplicate: already delivered as {receipt.inbound_id}"
    return receipt.status


# meiva:note
# `content` with the last `_TAIL_LINES` lines of `tail_file` appended (or why it is
# unavailable).
#
# Delivering the notice is the primary contract; the tail is a rider. An unreadable tail
# file must not abort the POST — the failure is surfaced inside the delivered message
# instead, so the agent still learns its command finished and sees why the tail is missing.
def _with_tail(content: str, tail_file: str) -> str:
    try:
        with Path(tail_file).open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - _TAIL_BYTES))
            tail = "\n".join(f.read().decode("utf-8", errors="replace").splitlines()[-_TAIL_LINES:])
    except OSError as e:
        return content + f"\n\n[tail unavailable: {e}]"
    if tail.strip():
        return content + f"\n\nLast output ({tail_file}):\n{tail.strip()}"
    return content


# meiva:note
# A transient gateway answer worth another attempt; the last one is the answer the caller
# sees, so it carries the response.
class _TransientReplyError(Exception):
    def __init__(self, response: httpx.Response) -> None:
        super().__init__(f"transient gateway reply {response.status_code}")
        self.response = response


# meiva:note
# One idempotency key covers every attempt, so a retry after an ambiguous failure cannot
# deliver twice. Waits are 0.5s then 1s; a final transport failure is re-raised as it came.
def _is_transient(error: Exception) -> bool:
    return isinstance(error, (_TransientReplyError, *RETRYABLE_NETWORK_ERRORS))


_SEND_POLICY = Policy(
    max_attempts=3,
    backoff=ExponentialBackoff(base=0.5, factor=2.0),
    jitter="none",
    classify=_is_transient,
    respect_retry_after=False,
)


# meiva:note
# Deliver with bounded same-key retries and expose the final failure.
def send_agent_message(
    access: GatewayAccess,
    agent_id: int,
    content: str,
    *,
    source: str,
    tail_file: str | None = None,
    completion: bool = False,
    idempotency_key: str,
) -> SendReceipt:
    if tail_file is not None:
        content = _with_tail(content, tail_file)
    headers = {**gateway_auth_headers(access), **keyed_headers(idempotency_key)}
    body = {
        "content": content,
        "source": source,
        **({"completion_notice": True} if completion else {}),
    }
    url = _api(access, f"agents/{agent_id}/messages")

    def attempt() -> httpx.Response:
        response = http_dial.post(url, json=body, timeout=_TIMEOUT_S, headers=headers)
        if retryable_response(response):
            raise _TransientReplyError(response)
        return response

    try:
        response = retry(_SEND_POLICY)(attempt)
    except _TransientReplyError as last:
        response = last.response
    if response.status_code >= 400:
        print(response.text, file=sys.stderr)
    response.raise_for_status()
    answer = _SendAnswer.model_validate_json(response.content)
    return SendReceipt(
        status=str(answer.status), inbound_id=answer.inbound_id, duplicate=answer.duplicate
    )


# meiva:note
# `meiva agents interrupt <id> -m TEXT` — POST /api/agents/{id}/interrupt.
#
# Interrupts the agent's running turn and delivers `TEXT` to it as a chat from `--source`, after a
# note that the turn was interrupted by that source. Reports `interrupted`, or `not_running` when
# there was no turn (the message is then delivered like `send`).
def cmd_agents_interrupt(
    access: GatewayAccess, agent_id: int, *, message: str, source: str | None = None
) -> int:
    if not message.strip():
        print("interrupt requires a non-blank --message", file=sys.stderr)
        return 1
    resp = http_dial.post(
        _api(access, f"agents/{agent_id}/interrupt"),
        json={**_explicit_caller(source), "message": message},
        timeout=_TIMEOUT_S,
        headers=gateway_auth_headers(access),
    )
    resp.raise_for_status()
    answer = InterruptAgentResponse.model_validate(resp.json())
    print(f"  ✓ agent {agent_id} interrupt: {answer.status.value}")
    return 0


# meiva:note
# `meiva agents restart <id> [--config JSON]` — POST /api/agents/{id}/restart.
#
# The agent exits after its current turn and a fresh process is respawned attached to the
# same agent_id (history preserved). `--config` merges a per-agent overlay before the
# restart.
def _require_appointment_source(at: str | None, source: str | None) -> None:
    if at is not None and source is None:
        raise ProvenanceError("--at requires explicit --source")


def _restart_caller(
    agent_id: int,
    *,
    source: str | None,
    caller_agent_id: str | None,
    at: str | None,
    at_turn_end: bool,
    scheduled_attempt: bool,
) -> dict[str, object]:
    own_source = f"agent:{agent_id}"
    if source is None and caller_agent_id == str(agent_id) and not scheduled_attempt:
        source = own_source
    own_restart = source == own_source and not scheduled_attempt
    if at is not None and (at_turn_end or own_restart):
        raise ProvenanceError("--at cannot be combined with a turn-end self restart")
    if at_turn_end and not own_restart:
        raise ProvenanceError(
            f"--at-turn-end requires --source {own_source} and an immediate request"
        )
    _require_appointment_source(at, source)
    caller: dict[str, object] = {**_explicit_caller(source)}
    if own_restart:
        caller["at_turn_end"] = True
    return caller


def _report_restart(resp: httpx.Response, agent_id: int, *, scheduled: bool, deferred: bool) -> int:
    if resp.is_client_error:
        try:
            detail = response_object(resp).get("detail")
        except ValueError:
            detail = None
        print(
            f"agent {agent_id} restart refused ({resp.status_code}): "
            f"{detail or resp.reason_phrase}",
            file=sys.stderr,
        )
        return 1
    resp.raise_for_status()
    if scheduled:
        answer = response_object(resp)
        print(
            f"schedule_id={answer['schedule_id']} run_at={answer['run_at']}; "
            f"cancel: meiva schedules cancel {answer['schedule_id']}"
        )
        return 0

    status = response_object(resp).get("status")
    suffix = " (applies after the current turn ends)" if deferred and status == "enqueued" else ""
    print(f"  ✓ agent {agent_id} restart: {status}{suffix}")
    return 0


def cmd_agents_restart(
    access: GatewayAccess,
    agent_id: int,
    config_json: str | None = None,
    *,
    source: str | None = None,
    message: str | None = None,
    at: str | None = None,
    scheduled_attempt: bool = False,
    at_turn_end: bool = False,
    caller_agent_id: str | None = None,
) -> int:
    caller = _restart_caller(
        agent_id,
        source=source,
        caller_agent_id=caller_agent_id,
        at=at,
        at_turn_end=at_turn_end,
        scheduled_attempt=scheduled_attempt,
    )
    if not message or not message.strip():
        print("restart requires a non-blank --message", file=sys.stderr)
        return 1
    url = _api(
        access, f"agents/{agent_id}/restart" + ("/scheduled-attempt" if scheduled_attempt else "")
    )
    payload = {**caller, "message": message}
    if config_json is not None:
        try:
            config_overlay = loads(config_json)
        except ValueError as exc:
            print(f"invalid config JSON: {exc}", file=sys.stderr)
            return 1
        if not isinstance(config_overlay, dict):
            print("config must be a JSON object", file=sys.stderr)
            return 1
        payload["config_overlay"] = config_overlay
    resp = http_dial.post(
        url,
        params={"at": at} if at is not None else None,
        json=payload,
        timeout=_TIMEOUT_S,
        headers=gateway_auth_headers(access),
    )
    return _report_restart(
        resp, agent_id, scheduled=at is not None, deferred="at_turn_end" in caller
    )


# meiva:note
# `meiva agents compact <id>` — POST /api/agents/{id}/compact.
#
# Queues a compact request; the agent summarizes its history at its next turn.
def cmd_agents_compact(access: GatewayAccess, agent_id: int) -> int:
    resp = http_dial.post(
        _api(access, f"agents/{agent_id}/compact"),
        timeout=_TIMEOUT_S,
        headers=gateway_auth_headers(access),
    )
    resp.raise_for_status()
    queued = CompactAgentResponse.model_validate(resp.json())
    print(f"  ✓ agent {agent_id} compact requested: inbound {queued.inbound_id}")
    return 0


# meiva:note
# `meiva agents transfer <id> --to <machine>` — POST /api/agents/{id}/transfer.
#
# Moves a quiescent native agent and its runner workspace to
# `to_machine` with a fenced Postgres cutover. Surfaces HTTP 4xx/5xx bodies on stderr
# before raising so operators see why a transfer was refused (e.g. running turn).
def cmd_agents_transfer(
    access: GatewayAccess,
    agent_id: int,
    *,
    to_machine: str,
    operation_key: str,
    source: str | None = None,
    message: str | None = None,
    at: str | None = None,
    scheduled_attempt: bool = False,
    timeout_s: float = _TRANSFER_TIMEOUT_S,
) -> int:
    _require_appointment_source(at, source)
    cleaned_machine = to_machine.strip()
    if not cleaned_machine:
        raise ValueError("to_machine cannot be empty")
    payload: dict[str, object] = {
        "to_machine": cleaned_machine,
        "operation_key": operation_key,
        **_explicit_caller(source),
        **({"message": message} if message is not None else {}),
    }
    try:
        resp = http_dial.post(
            _api(
                access,
                f"agents/{agent_id}/transfer" + ("/scheduled-attempt" if scheduled_attempt else ""),
            ),
            params={"at": at} if at is not None else None,
            json=payload,
            timeout=timeout_s,
            headers=gateway_auth_headers(access),
        )
    except httpx.TimeoutException:
        print(
            f"meiva: no answer from the gateway within {timeout_s:g}s; the transfer "
            "may still finish. Run the same command again with "
            f"--operation-key {operation_key} to read its outcome.",
            file=sys.stderr,
        )
        return 1
    if resp.status_code >= 400:
        print(resp.text, file=sys.stderr)
    resp.raise_for_status()
    if at is not None:
        answer = response_object(resp)
        print(
            f"schedule_id={answer['schedule_id']} run_at={answer['run_at']}; "
            f"cancel: meiva schedules cancel {answer['schedule_id']}"
        )
        return 0

    ans = TransferAgentResponse.model_validate(resp.json())
    extras: list[str] = []
    if ans.killed_shell_sessions:
        extras.append(
            f"killed {len(ans.killed_shell_sessions)} shell session(s): "
            f"{', '.join(str(s) for s in ans.killed_shell_sessions)}"
        )
    if ans.harnesses_not_transferred:
        extras.append(
            "sessions not transferred (kept on "
            f"{ans.from_machine}): {', '.join(ans.harnesses_not_transferred)}"
        )
    rider = f" — {'; '.join(extras)}" if extras else ""
    print(
        f"  ✓ agent {agent_id} transfer: {ans.from_machine} -> {ans.to_machine} "
        f"({ans.agent_status}, {ans.files_transferred} file(s), {ans.bytes_transferred} B){rider}"
    )
    return 0


def cmd_agents_repair_history(
    access: GatewayAccess, agent_id: int, *, from_machine: str, dry_run: bool
) -> int:
    response = http_dial.post(
        _api(access, f"agents/{agent_id}/transfer/repair-history"),
        json={"from_machine": from_machine, "dry_run": dry_run},
        headers=gateway_auth_headers(access),
        timeout=_TRANSFER_TIMEOUT_S
        if dry_run
        else _TRANSFER_TIMEOUT_S + HISTORY_TRANSFER_BYTES / HISTORY_PART_BYTES,
    )
    if response.status_code >= 400:
        print(response.text, file=sys.stderr)
    response.raise_for_status()
    print(json.dumps(response_object(response), indent=2))
    return 0
