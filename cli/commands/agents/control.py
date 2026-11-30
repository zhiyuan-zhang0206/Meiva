# meiva:note
# Agent control CLI: ordinary send, terminate, interrupt, restart and resurrection.
#
# Every verb is a thin client over the gateway's /api/agents surface, and takes the
# `GatewayAccess` its handler built from the invocation's configuration.

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

import httpx
from pydantic import BaseModel, JsonValue

from base.agents.messages.delivery.retry import retryable_response
from base.agents.messages.envelope import validate_source
from base.agents.recovery.breaker import HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS
from base.api_contracts.agent_contract import ShellSessionKillTiming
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
def _explicit_caller(source: str | None, *, field: str = "source") -> dict[str, str]:
    if source is None:
        return {}
    return {field: _validated_source_arg(source)}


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
    if not answer.supported:
        print("meiva: this database does not support agent visibility", file=sys.stderr)
        return 1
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
    if answer.visibility_supported is False:
        print("meiva: this database does not support agent visibility", file=sys.stderr)
        return 1
    return 0


def _api(access: GatewayAccess, path: str) -> str:
    return f"{gateway_api_base(access.gateway_url)}/api/{path}"


# meiva:note
# Render one agent directory page and its continuation cursor.
def cmd_agents_ls(
    access: GatewayAccess,
    *,
    scope: str = "live",
    query: str = "",
    before_id: int | None = None,
    limit: int = 100,
) -> int:
    params: dict[str, str | int] = {"scope": scope, "query": query, "limit": limit}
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
# key. Final errors are exposed. Normal delivery can wake a terminated target on its home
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
# restart. A dead agent returns `already_terminated` — use `resurrect` instead.
def _require_appointment_source(at: str | None, source: str | None) -> None:
    if at is not None and source is None:
        raise ProvenanceError("--at requires explicit --source")


def cmd_agents_restart(
    access: GatewayAccess,
    agent_id: int,
    config_json: str | None = None,
    *,
    source: str | None = None,
    message: str | None = None,
    at: str | None = None,
    scheduled_attempt: bool = False,
) -> int:
    _require_appointment_source(at, source)
    if not message or not message.strip():
        print("restart requires a non-blank --message", file=sys.stderr)
        return 1
    url = _api(
        access, f"agents/{agent_id}/restart" + ("/scheduled-attempt" if scheduled_attempt else "")
    )
    payload: dict[str, object] = {**_explicit_caller(source), "message": message}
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
        json=payload or None,
        timeout=_TIMEOUT_S,
        headers=gateway_auth_headers(access),
    )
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
    if at is not None:
        answer = response_object(resp)
        print(
            f"schedule_id={answer['schedule_id']} run_at={answer['run_at']}; "
            f"cancel: meiva schedules cancel {answer['schedule_id']}"
        )
        return 0

    print(f"  ✓ agent {agent_id} restart: {response_object(resp).get('status')}")
    return 0


# meiva:note
# `meiva agents resurrect <id>` — POST /api/agents/{id}/resurrect.
#
# Brings a terminated agent back: a fresh process is respawned attached to the same agent_id
# (history preserved). An already-running agent returns `already_alive`.
def cmd_agents_resurrect(
    access: GatewayAccess,
    agent_id: int,
    *,
    source: str | None = None,
    message: str | None = None,
) -> int:
    payload: dict[str, object] = {**_explicit_caller(source, field="resurrected_by")}
    if message is not None:
        payload["prompt"] = message
    resp = http_dial.post(
        _api(access, f"agents/{agent_id}/resurrect"),
        json=payload or None,
        timeout=_TIMEOUT_S,
        headers=gateway_auth_headers(access),
    )
    resp.raise_for_status()
    print(f"  ✓ agent {agent_id} resurrect: {response_object(resp).get('status')}")
    return 0


# meiva:note
# Shared POST for `terminate` (graceful) and `kill` (force) — both hit
# POST /api/agents/{id}/terminate, differing only in the `force` flag.
#
# An explicit source is forwarded unchanged; the environment is never consulted (user ruling
# 2026-09-20). Omitting it claims no provenance and leaves the server default in place.
# `kill_all_shell_sessions` is sent only when set; the output reports what the kill did, so
# it is verifiable from the output alone.
def _terminate(
    access: GatewayAccess,
    agent_id: int,
    *,
    force: bool,
    source: str | None = None,
    kill_all_shell_sessions: bool = False,
    message: str | None = None,
) -> int:
    verb = "kill" if force else "terminate"
    kill_flag = {"kill_all_shell_sessions": True} if kill_all_shell_sessions else {}
    msg_field = {"message": message} if message is not None else {}
    resp = http_dial.post(
        _api(access, f"agents/{agent_id}/terminate"),
        json={"force": force, **kill_flag, **msg_field, **_explicit_caller(source)},
        timeout=_TIMEOUT_S,
        headers=gateway_auth_headers(access),
    )
    resp.raise_for_status()
    data = _TerminateAnswer.model_validate_json(resp.content)
    suffix = _shell_sessions_suffix(data.shell_sessions, requested=kill_all_shell_sessions)
    print(f"  ✓ agent {agent_id} {verb}: {data.status}{suffix}")
    return 0


# meiva:note
# What the gateway reports of the shell sessions a terminate asked to kill: when they die, and for
# an immediate kill which sessions did.
class _ShellKillReport(BaseModel):
    when: JsonValue
    killed: list[int] | None = None


# meiva:note
# The gateway's answer to a terminate or kill, as far as the status line reads it.
class _TerminateAnswer(BaseModel):
    status: str | None = None
    shell_sessions: _ShellKillReport | None = None


# meiva:note
# Render the response's shell-session kill report for the status line.
#
# A requested kill answered without a report came from a version that does not know the
# option: nothing was killed, and the output says so.
def _shell_sessions_suffix(shell: _ShellKillReport | None, *, requested: bool) -> str:
    if shell is None:
        return " — shell sessions NOT killed (its runner predates the option)" if requested else ""
    if ShellSessionKillTiming(shell.when) is ShellSessionKillTiming.AT_EXIT:
        return " — its shell sessions are killed when it exits"
    if shell.killed is None:
        raise ValueError("the shell-session report names no killed sessions")
    killed = shell.killed
    if not killed:
        return " — no shell sessions to kill"
    return f" — killed {len(killed)} shell session(s): {', '.join(str(i) for i in killed)}"


# meiva:note
# `meiva agents terminate <id>` — graceful stop: the agent exits after processing its
# current turn.
#
# For an agent wedged mid-turn (a hung step) that cannot reach the graceful exit, use
# `kill`. A terminated agent is resurrected by any new message, including its own shells' and
# watchers' messages. With `--kill-all-shell-sessions` every shell session it owns on its
# home machine is killed too, silently: right before the termination applies (after the
# agent's last step), or right away when it is already terminated.
def cmd_agents_terminate(
    access: GatewayAccess,
    agent_id: int,
    *,
    source: str | None = None,
    kill_all_shell_sessions: bool = False,
    message: str | None = None,
) -> int:
    return _terminate(
        access,
        agent_id,
        force=False,
        source=source,
        kill_all_shell_sessions=kill_all_shell_sessions,
        message=message,
    )


# meiva:note
# `meiva agents kill <id>` — request forceful interruption.
#
# Hosted work may return enqueued while it drains; this is acceptance, not observed exit. The
# response acknowledges the host lifecycle request; completion is asynchronous.
# `--kill-all-shell-sessions` also kills every shell session the agent owns on its home
# machine, right away (see `terminate`). A kill supersedes an earlier graceful terminate's
# request, so pass the option here too if still wanted.
def cmd_agents_kill(
    access: GatewayAccess,
    agent_id: int,
    *,
    source: str | None = None,
    kill_all_shell_sessions: bool = False,
    message: str | None = None,
) -> int:
    return _terminate(
        access,
        agent_id,
        force=True,
        source=source,
        kill_all_shell_sessions=kill_all_shell_sessions,
        message=message,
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
# Moves a quiescent (`idling` or `terminated`) native agent and its runner workspace to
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
    resp = http_dial.post(
        _api(
            access,
            f"agents/{agent_id}/transfer" + ("/scheduled-attempt" if scheduled_attempt else ""),
        ),
        params={"at": at} if at is not None else None,
        json=payload,
        timeout=_TRANSFER_TIMEOUT_S,
        headers=gateway_auth_headers(access),
    )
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
