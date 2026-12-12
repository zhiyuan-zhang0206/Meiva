from __future__ import annotations

import asyncio
from collections.abc import Mapping
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.lm.harness import HarnessInput
from base.lm.harness.base_session import SessionClock
from services.agent_runner.agent_host.invocation.provider.claude_record import (
    ClaudeOwnerRecord,
    prove_owner_turn,
    read_owner_reply,
)
from services.agent_runner.agent_host.invocation.provider.owner_turn import (
    OwnerHarnessConfig,
    run_owner_turn,
)

from .owner_turn_types import OwnerTurnInput, OwnerTurnNotSubmittedError, OwnerTurnResult

# meiva:link base/lm/harness/docs/owner-turn.md


class OwnerHarnessAdapter:
    def __init__(
        self,
        configs: Mapping[UUID, OwnerHarnessConfig],
        *,
        timeout_seconds: float,
        clock: SessionClock,
    ) -> None:
        self._configs = dict(configs)
        self._timeout_seconds = timeout_seconds
        self._clock = clock

    async def run_turn(self, request: OwnerTurnInput) -> OwnerTurnResult:
        inbound = request.inbound
        config = self._configs[inbound.receipt.agent]
        if inbound.kind != "chat" or not inbound.content.strip():
            raise OwnerTurnNotSubmittedError("Owner harness accepts text chat input")
        if config.harness is not Harness.CLAUDE_CODE:
            raise OwnerTurnNotSubmittedError("No owner-local record verifier for this harness")
        previous = request.previous
        if previous is not None and previous.harness != config.harness.value:
            raise OwnerTurnNotSubmittedError(
                "The confirmed provider session belongs to a different harness"
            )
        resume = previous.session_id if previous is not None else config.initial_session_id
        input_key = inbound.receipt.inbox_operation_id
        result = await run_owner_turn(
            config,
            HarnessInput.of(input_key, inbound.content),
            resume=resume,
            timeout_seconds=self._timeout_seconds,
            clock=self._clock,
        )
        if result.status == "not_submitted":
            raise OwnerTurnNotSubmittedError(result.detail or "Provider startup failed")
        if result.status != "completed":
            raise RuntimeError(result.detail or "Provider outcome is unknown")
        evidence = await asyncio.to_thread(
            prove_owner_turn, config.provider_home, config.workspace, result.session_id, input_key
        )
        body = await asyncio.to_thread(
            read_owner_reply, config.provider_home, config.workspace, evidence
        )
        ref = evidence.model_dump_json()
        return OwnerTurnResult(
            harness="claude_code",
            session_id=evidence.session_id,
            provider_turn_id=evidence.turn_id,
            evidence_ref=ref,
            reply_ref=ref if body.strip() else None,
        )

    async def read_reply(self, agent: UUID, result: OwnerTurnResult) -> str:
        config = self._configs[agent]
        if result.harness != config.harness.value or result.reply_ref != result.evidence_ref:
            raise RuntimeError("The provider reply reference is inconsistent with the turn")
        evidence = ClaudeOwnerRecord.model_validate_json(result.evidence_ref)
        if (evidence.session_id, evidence.turn_id) != (result.session_id, result.provider_turn_id):
            raise RuntimeError("The provider reply reference names a different turn")
        return await asyncio.to_thread(
            read_owner_reply, config.provider_home, config.workspace, evidence
        )
