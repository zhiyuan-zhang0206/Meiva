"""The Meiva Harness's local stop authority.

The host signals an interrupt with a frame on stdin; the harness turns it into the same
``MeivaHarnessStopAuthority`` contract the in-process loop used, and turns a stalled invocation into its
own local stall stop. Nothing durable lives here: the stop receipt rides the final checkpoint.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from base.agents.messages.inbound import InterruptReason
from base.clock import Clock
from base.native_process.runtime_incarnation import StopReceipt, StopRequest
from base.native_process.stop_timing import CANCEL_UNWIND_TIMEOUT_S
from meiva.support.turn_resources import MeivaHarnessTurn
from meiva_harness.agent.runtime.meiva_harness_contract import MeivaHarnessStopAuthority


@dataclass(slots=True)
class LocalStopAuthority:
    agent_id: UUID
    started_at: datetime
    clock: Clock
    _next_command_id: int = 1
    _pending: StopRequest | None = None
    _current: MeivaHarnessTurn | None = None
    _turn: int = 0
    _interrupted: bool = False

    @property
    def authority(self) -> MeivaHarnessStopAuthority:
        return MeivaHarnessStopAuthority(self._open_turn, self._claim_stall, self._seal_unwound)

    def request_interrupt(
        self, *, reason: InterruptReason = InterruptReason.USER, source: str = "user"
    ) -> None:
        if self._interrupted or self._pending is not None:
            return
        current = self._current
        if current is not None and current.active_stop is not None:
            return
        turn = current.turn if current is not None else max(self._turn, 1)
        self._pending = self._request("interrupt", reason, source, turn, CANCEL_UNWIND_TIMEOUT_S)

    def _request(
        self,
        kind: Literal["interrupt", "stall"],
        reason: InterruptReason,
        source: str,
        turn: int,
        timeout: float,
    ) -> StopRequest:
        request = StopRequest(
            command_id=self._next_command_id,
            kind=kind,
            turn=turn,
            reason=reason,
            source=source,
            deadline=self.clock.now() + timedelta(seconds=timeout),
        )
        self._next_command_id += 1
        return request

    async def _open_turn(self, turn: int) -> MeivaHarnessTurn:
        if self._current is not None and self._current.turn == turn:
            return self._current
        current = MeivaHarnessTurn(
            self.agent_id,
            turn,
            self._poll_stop,
            started_at=self.started_at,
        )
        self._current = current
        self._turn = turn
        if self._pending is not None and self._pending.turn != turn:
            self._pending = None
        return current

    async def _poll_stop(self, kind: Literal["restart"] | None) -> StopRequest | None:
        if kind is not None:
            return None
        request, self._pending = self._pending, None
        return request

    async def _claim_stall(self, turn: int, timeout: float) -> StopRequest:
        if timeout <= 0 or (self._current is not None and self._current.turn != turn):
            raise ValueError(
                "Meiva harness stall must target the active turn with a positive timeout"
            )
        return self._request(
            "stall",
            InterruptReason.SYSTEM,
            "system:stall_guard",
            turn,
            timeout,
        )

    async def _seal_unwound(self, receipt: StopReceipt) -> None:
        if receipt.state == "stopped" and receipt.request.kind in ("interrupt", "stall"):
            self._interrupted = True


__all__ = ["LocalStopAuthority"]
