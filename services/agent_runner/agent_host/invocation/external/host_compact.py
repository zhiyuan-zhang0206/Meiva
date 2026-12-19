"""The user's `/compact` composer command on an external harness."""

from __future__ import annotations

from base.api_contracts.agent_contract import Harness
from base.lm.harness import HarnessCompactError, HarnessInput
from services.agent_runner.agent_host.invocation.host_local import (
    COMPACT_PROVIDER_TURN_ID,
    HarnessOutcomeStatus,
    HarnessTurn,
    HarnessTurnOutcome,
    TurnResultLike,
)
from services.agent_runner.agent_host.invocation.host_turn_types import HostTurnNotSubmittedError
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig
from services.agent_runner.agent_host.invocation.provider.reply_stream import VisibleDraft

from .host_agy_residents import HostAgyResidents
from .host_residents import HostResidents

COMPACT_EVIDENCE_REF = "compact"


def is_compact_result(result: TurnResultLike) -> bool:
    return result.provider_turn_id == COMPACT_PROVIDER_TURN_ID


async def compact_turn(
    cli: HostResidents,
    agy: HostAgyResidents,
    request: HarnessTurn,
    config: HostHarnessConfig,
    *,
    draft: VisibleDraft | None,
) -> HarnessTurnOutcome:
    agent = request.inbound.receipt.agent
    previous = request.previous
    resume = (
        previous.result.session_id
        if previous is not None and previous.result.harness == config.harness.value
        else None
    )
    entry = HarnessInput.of(request.key, "/compact")
    try:
        if config.harness is Harness.ANTIGRAVITY:
            session_id = await agy.compact(request, config, resume)
        else:
            session_id = await cli.compact(agent, config, entry, resume, draft=draft)
    except HarnessCompactError as error:
        raise HostTurnNotSubmittedError(f"Context compaction failed: {error}") from error
    if not session_id:
        raise HostTurnNotSubmittedError("Context compaction failed: no session identity")
    return HarnessTurnOutcome(
        HarnessOutcomeStatus.COMPLETED,
        config.harness.value,
        session_id=session_id,
        provider_turn_id=COMPACT_PROVIDER_TURN_ID,
        input_keys=(request.key,),
    )
