# meiva:note
# Cancel the agent's running turn through this machine's agent host.

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

import httpx

from base.daemon.health import PROBE_TIMEOUT_S
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.proc import process_alive
from base.lm.harness.registration import RegistrationStore
from base.native_process.stop_timing import CANCEL_UNWIND_TIMEOUT_S, CLOCK_READ_TIMEOUT_S
from base.paths import harness_registrations_dir
from ops.rpc_schemas import ReleaseAgentRequest, ReleaseAgentResponse

_log = logging.getLogger(__name__)


# meiva:note
# The values this machine's agent host is reached by.
#
# `home` is the data home whose browser-mcp socket a terminated agent's pages are released
# through, and `health_port` is the loopback port of the host's health server, which serves
# `POST /cancel-turn`. The entry that serves a lifecycle op reads both once.
@dataclass(frozen=True)
class LocalAgentHost:
    home: Path
    health_port: int


# meiva:note
# Cancel the agent's running turn on this machine's agent host.
#
#     Dials the host's loopback health port (`POST /cancel-turn`); the host cancels the turn
#     task with its bounded unwind and answers whether one was running. `rearm` (an interrupt's)
#     has the host start the next turn at once when a wake arrived during the cancelled one. The agent's row is not
#     touched.
async def cancel_hosted_turn(agent_id: int, *, host: LocalAgentHost, rearm: bool = False) -> bool:
    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
        resp = await client.post(
            f"http://127.0.0.1:{host.health_port}/cancel-turn",
            json={"agent_id": agent_id, "rearm": rearm},
        )
        resp.raise_for_status()
    answer = object_of(resp.json)
    cancelled = answer.get("cancelled") if is_object_dict(answer) else None
    if not isinstance(cancelled, bool):
        raise TypeError(f"cancel-turn answered {answer!r}, not an object with a boolean cancelled")
    return cancelled


# meiva:note
# Accelerate a force terminate by cancelling the agent's turn task.
#
#     The terminated row is already committed, so a transport or HTTP-status failure is logged
#     at WARNING with the exception and swallowed: a turn that keeps running ends at its next
#     ownership check.
async def cancel_hosted_turn_best_effort(agent_id: int, *, host: LocalAgentHost) -> None:
    try:
        await cancel_hosted_turn(agent_id, host=host)
    except httpx.HTTPError:
        _log.warning(
            "hosted turn-cancel call for agent %s failed (non-fatal; the agent is "
            "terminated and its running turn ends at the next ownership check)",
            agent_id,
            exc_info=True,
        )


class TransferSourceDrainError(RuntimeError):
    pass


def _source_host_pid(pidfile: Path) -> int | None:
    try:
        pid = int(pidfile.read_text(encoding="ascii").strip())
    except FileNotFoundError:
        return None
    if pid <= 0:
        raise ValueError("host pidfile must name a positive process id")
    return pid if process_alive(pid) else None


def _verify_source_after_drain(
    agent_id: int, *, home: Path, pidfile: Path, pid: int | None
) -> None:
    if _source_host_pid(pidfile) != pid:
        raise TransferSourceDrainError("source agent host changed during drain")
    registration = RegistrationStore(harness_registrations_dir(home=home)).read(agent_id)
    if registration is not None and (
        registration.agent_id != agent_id
        or registration.controller_pid <= 0
        or process_alive(registration.controller_pid)
    ):
        raise TransferSourceDrainError("source provider still has a live or invalid registration")


async def drain_transfer_source(
    agent_id: int, *, transfer_id: str, host: LocalAgentHost, pidfile: Path
) -> None:
    try:
        pid = await asyncio.to_thread(_source_host_pid, pidfile)
        if pid is not None:
            await _drain_live_source(agent_id, transfer_id=transfer_id, host=host, pid=pid)
        await asyncio.to_thread(
            _verify_source_after_drain, agent_id, home=host.home, pidfile=pidfile, pid=pid
        )
    except (OSError, ValueError, TypeError, httpx.HTTPError) as exc:
        raise TransferSourceDrainError(f"cannot verify source writer drain: {exc}") from exc


async def _drain_live_source(
    agent_id: int, *, transfer_id: str, host: LocalAgentHost, pid: int
) -> None:
    # meiva:link gateway/agents/docs/agent-transfer.md
    timeout = 2 * CANCEL_UNWIND_TIMEOUT_S + CLOCK_READ_TIMEOUT_S + PROBE_TIMEOUT_S
    identity = {"pid": pid, "home": str(host.home), "transfer_id": transfer_id}
    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
        response = await client.post(
            f"http://127.0.0.1:{host.health_port}/drain-transfer-source",
            json={"agent_id": agent_id, **identity},
        )
        _ = response.raise_for_status()
    answer = object_of(response.json)
    if (
        not is_object_dict(answer)
        or answer.get("drained") is not True
        or any(answer.get(field) != value for field, value in identity.items())
    ):
        raise TransferSourceDrainError("source agent host replied without a matching drain receipt")


async def release_agent_on_host(
    agent_id: int, body: ReleaseAgentRequest, *, host: LocalAgentHost
) -> ReleaseAgentResponse:
    timeout = 2 * CANCEL_UNWIND_TIMEOUT_S + CLOCK_READ_TIMEOUT_S + PROBE_TIMEOUT_S
    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
        response = await client.post(
            f"http://127.0.0.1:{host.health_port}/release-agent",
            json={"agent_id": agent_id, "request": body.model_dump(mode="json")},
        )
        _ = response.raise_for_status()
    return ReleaseAgentResponse.model_validate_json(response.content)


async def prepare_harness_switch(agent_id: int, *, host: LocalAgentHost) -> bool:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
            resp = await client.post(
                f"http://127.0.0.1:{host.health_port}/prepare-harness-switch",
                json={"agent_id": agent_id},
            )
            resp.raise_for_status()
            return True
    except httpx.HTTPError:
        _log.warning(
            "prepare_harness_switch call for agent %s failed (non-fatal)",
            agent_id,
            exc_info=True,
        )
        return False
