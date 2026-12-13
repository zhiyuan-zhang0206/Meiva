from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import replace
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.lm.harness import HarnessInput
from base.lm.harness.base_session import SessionClock
from services.agent_runner.agent_host.invocation.provider.agy_record import (
    AgyOwnerRecord,
    prove_agy_owner_turn,
    read_agy_owner_reply,
)
from services.agent_runner.agent_host.invocation.provider.claude_record import (
    ClaudeOwnerRecord,
    prove_owner_turn,
    read_owner_reply,
)
from services.agent_runner.agent_host.invocation.provider.codex_record import (
    CodexOwnerRecord,
    prove_codex_owner_turn,
    read_codex_owner_reply,
)
from services.agent_runner.agent_host.invocation.provider.owner_turn import (
    OwnerHarnessConfig,
    OwnerHarnessOutcome,
    OwnerToolLaunch,
    run_owner_turn,
)

from .owner_turn_types import (
    OwnerProviderStatus,
    OwnerTurnInput,
    OwnerTurnNotSubmittedError,
    OwnerTurnResult,
)

# meiva:link base/lm/harness/docs/owner-turn.md


class OwnerHarnessAdapter:
    def __init__(
        self,
        configs: Mapping[UUID, OwnerHarnessConfig],
        *,
        timeout_seconds: float,
        clock: SessionClock,
        register_tools: Callable[[OwnerTurnInput, OwnerHarnessConfig], OwnerToolLaunch]
        | None = None,
    ) -> None:
        self._configs = dict(configs)
        self._timeout_seconds = timeout_seconds
        self._clock = clock
        self._register_tools = register_tools

    async def run_turn(self, request: OwnerTurnInput) -> OwnerTurnResult:
        inbound = request.inbound
        config = self._configs[inbound.receipt.agent]
        if inbound.kind != "chat" or not inbound.content.strip():
            raise OwnerTurnNotSubmittedError("Owner harness accepts text chat input")
        if config.harness is Harness.MEIVA:
            raise OwnerTurnNotSubmittedError("No owner-local record verifier for this harness")
        previous = request.previous
        if previous is not None and previous.harness != config.harness.value:
            raise OwnerTurnNotSubmittedError(
                "The confirmed provider session belongs to a different harness"
            )
        if previous is not None:
            _ = await asyncio.to_thread(_read_reply, config, previous)
        resume = previous.session_id if previous is not None else config.initial_session_id
        input_key = inbound.receipt.inbox_operation_id
        if self._register_tools is not None:
            config = replace(config, tools=self._register_tools(request, config))
        result = await run_owner_turn(
            config,
            HarnessInput.of(input_key, inbound.content),
            resume=resume,
            timeout_seconds=self._timeout_seconds,
            clock=self._clock,
        )
        if result.status == "not_submitted":
            raise OwnerTurnNotSubmittedError(result.detail or "Provider startup failed")
        if result.status != "completed" or result.session_id is None:
            raise RuntimeError(result.detail or "Provider outcome is unknown")
        return await asyncio.to_thread(_verified_result, config, result, input_key)

    async def read_reply(self, agent: UUID, result: OwnerTurnResult) -> str:
        config = self._configs[agent]
        if result.harness != config.harness.value or result.reply_ref != result.evidence_ref:
            raise RuntimeError("The provider reply reference is inconsistent with the turn")
        return await asyncio.to_thread(_read_reply, config, result)


def _verified_result(
    config: OwnerHarnessConfig, outcome: OwnerHarnessOutcome, input_key: str
) -> OwnerTurnResult:
    if outcome.session_id is None:
        raise RuntimeError("Provider outcome has no session identity")
    provider_status: OwnerProviderStatus | None = None
    if config.harness is Harness.CODEX:
        if outcome.provider_turn_id is None:
            raise RuntimeError("Codex result has no native turn identity")
        codex = prove_codex_owner_turn(
            config.provider_home,
            outcome.session_id,
            outcome.provider_turn_id,
            input_key,
            floor=outcome.codex_floor,
        )
        body = read_codex_owner_reply(config.provider_home, codex)
        evidence, harness = codex, "codex"
    elif config.harness is Harness.ANTIGRAVITY:
        if outcome.agy_projection is None or outcome.agy_stop_reason is None:
            raise RuntimeError("Antigravity result has no native planner evidence")
        agy = prove_agy_owner_turn(
            config.provider_home,
            outcome.session_id,
            input_key,
            outcome.agy_projection,
            outcome.agy_stop_reason,
        )
        body = read_agy_owner_reply(config.provider_home, agy)
        provider_status = agy.provider_status
        evidence, harness = agy, "antigravity"
    else:
        claude = prove_owner_turn(
            config.provider_home,
            config.workspace,
            outcome.session_id,
            input_key,
            floor=outcome.record_floor,
        )
        body = read_owner_reply(config.provider_home, config.workspace, claude)
        evidence, harness = claude, "claude_code"
    ref = evidence.model_dump_json()
    return OwnerTurnResult(
        harness=harness,
        session_id=evidence.session_id,
        provider_turn_id=evidence.turn_id,
        evidence_ref=ref,
        reply_ref=ref if body.strip() else None,
        provider_status=provider_status,
    )


def _read_reply(config: OwnerHarnessConfig, result: OwnerTurnResult) -> str:
    if result.harness == "codex":
        codex = CodexOwnerRecord.model_validate_json(result.evidence_ref)
        _check_identity(result, codex.session_id, codex.turn_id)
        return read_codex_owner_reply(config.provider_home, codex)
    if result.harness == "antigravity":
        agy = AgyOwnerRecord.model_validate_json(result.evidence_ref)
        _check_identity(result, agy.session_id, agy.turn_id)
        if agy.provider_status != result.provider_status:
            raise RuntimeError("Antigravity provider stop disagrees with its native evidence")
        return read_agy_owner_reply(config.provider_home, agy)
    claude = ClaudeOwnerRecord.model_validate_json(result.evidence_ref)
    _check_identity(result, claude.session_id, claude.turn_id)
    return read_owner_reply(config.provider_home, config.workspace, claude)


def _check_identity(result: OwnerTurnResult, session_id: str, turn_id: str) -> None:
    if (session_id, turn_id) != (result.session_id, result.provider_turn_id):
        raise RuntimeError("The provider reply reference names a different turn")
