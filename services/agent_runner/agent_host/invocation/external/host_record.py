from __future__ import annotations

from datetime import datetime
from pathlib import Path

from base.api_contracts.agent_contract import Harness
from base.lm.pricing import PriceBook
from base.log import logger
from meiva.input_composer.reply_visibility import invalid_reply_text
from services.agent_runner.agent_host.invocation.host_local import (
    HostProviderStatus,
    public_reply_blocks,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostAgyStopWithoutProjectionError,
    HostTurnContractError,
    HostTurnInterruptedError,
    HostTurnNotSubmittedError,
    HostTurnOutcomeUnknownError,
    HostTurnResult,
)
from services.agent_runner.agent_host.invocation.provider.agy_background_record import (
    AgyBackgroundRecord,
    read_agy_background_reply,
)
from services.agent_runner.agent_host.invocation.provider.agy_record import (
    AGY_BACKGROUND_TURN,
    AgyHostRecord,
    prove_agy_host_turn,
    read_agy_reply_blocks,
)
from services.agent_runner.agent_host.invocation.provider.claude_record import (
    ClaudeHostRecord,
    consumed_claude_inputs,
    prove_absorbed_turn,
    prove_host_turn,
    read_host_reply,
)
from services.agent_runner.agent_host.invocation.provider.codex_record import (
    CodexHostRecord,
    prove_codex_host_turn,
    read_codex_host_reply,
    recover_codex_host_turn,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import (
    HostHarnessConfig,
    HostHarnessOutcome,
)
from services.agent_runner.agent_host.invocation.provider.usage_record import (
    HostUsageRow,
    extract_provider_turn_usage,
)

# meiva:link base/lm/harness/docs/host-turn.md


def require_completed(result: HostHarnessOutcome, resume: str | None) -> None:
    """Raise the typed host-turn failure for any provider outcome but a verifiable completion."""
    if result.status == "quota_exhausted" and result.quota is not None:
        raise result.quota
    if result.status == "auth_failed":
        logger.warning("Provider authentication failed; the turn failed as not submitted")
    if result.status in ("not_submitted", "auth_failed", "resume_mismatch"):
        raise HostTurnNotSubmittedError(result.detail or "Provider startup failed")
    if result.status == "interrupted":
        raise HostTurnInterruptedError(result.detail or "The provider ended the turn on request")
    if result.status == "unsealed_stop":
        detail = "Antigravity stopped without a verifiable provider projection"
        if resume is not None and result.session_id == resume:
            raise HostAgyStopWithoutProjectionError(detail)
        raise HostTurnOutcomeUnknownError(detail)
    if result.status != "completed":
        raise HostTurnOutcomeUnknownError(result.detail or "Provider outcome is unknown")
    if result.session_id is None:
        raise HostTurnContractError("Provider completed a turn without a session identity")


def verified_result(
    config: HostHarnessConfig,
    outcome: HostHarnessOutcome,
    input_key: str,
    *,
    recovery: bool = False,
) -> HostTurnResult:
    if outcome.status != "completed" or outcome.session_id is None:
        raise RuntimeError("Provider outcome has no session identity")
    provider_status: HostProviderStatus | None = None
    if config.harness is Harness.CODEX:
        if outcome.provider_turn_id is None:
            raise RuntimeError("Codex result has no provider turn identity")
        identity = (config.provider_home, outcome.session_id, outcome.provider_turn_id, input_key)
        codex = (
            recover_codex_host_turn(*identity, input_keys=outcome.input_keys)
            if recovery
            else prove_codex_host_turn(
                *identity, floor=outcome.codex_floor, input_keys=outcome.input_keys
            )
        )
        blocks = (read_codex_host_reply(config.provider_home, codex),)
        evidence, harness = codex, "codex"
    elif config.harness is Harness.ANTIGRAVITY:
        if outcome.agy_projection is None or outcome.agy_stop_reason is None:
            raise RuntimeError("Antigravity result has no provider planner evidence")
        agy = prove_agy_host_turn(
            config.provider_home,
            outcome.session_id,
            input_key,
            outcome.agy_projection,
            outcome.agy_stop_reason,
            input_keys=outcome.input_keys,
        )
        blocks = read_agy_reply_blocks(config.provider_home, agy)
        provider_status = agy.provider_status
        evidence, harness = agy, "antigravity"
    elif outcome.absorbed:
        claude = prove_absorbed_turn(
            config.provider_home,
            config.workspace,
            outcome.session_id,
            input_key,
            floor=outcome.record_floor,
        )
        blocks = (read_host_reply(config.provider_home, config.workspace, claude),)
        evidence, harness = claude, "claude_code"
    else:
        claude = prove_host_turn(
            config.provider_home,
            config.workspace,
            outcome.session_id,
            input_key,
            floor=outcome.record_floor,
            input_keys=outcome.input_keys,
        )
        blocks = (read_host_reply(config.provider_home, config.workspace, claude),)
        evidence, harness = claude, "claude_code"
    ref = evidence.model_dump_json()
    body = public_reply_blocks(blocks, "prefix")
    return HostTurnResult(
        harness=harness,
        session_id=evidence.session_id,
        provider_turn_id=evidence.turn_id,
        evidence_ref=ref,
        reply_ref=ref if body is not None else None,
        reply_mode="prefix",
        provider_status=provider_status,
        invalid_visibility=provider_status is None and any(map(invalid_reply_text, blocks)),
        input_keys=outcome.input_keys if len(outcome.input_keys) > 1 else (),
    )


def consumed_record_inputs(
    config: HostHarnessConfig | None, previous: HostTurnResult | None, keys: tuple[str, ...]
) -> frozenset[str] | None:
    """Which inputs the agent's Claude record shows consumed; None when no record answers."""
    if config is None or config.harness is not Harness.CLAUDE_CODE or previous is None:
        return None
    if previous.harness != config.harness.value:
        return None
    try:
        return consumed_claude_inputs(
            config.provider_home, config.workspace, previous.session_id, keys
        )
    except (OSError, ValueError):
        logger.opt(exception=True).warning(
            "Claude record {} could not be read", previous.session_id
        )
        return None


def cli_turn_result(config: HostHarnessConfig, claude: ClaudeHostRecord) -> HostTurnResult:
    """The result of a turn the Claude CLI ran by itself, from its record proof.

    It carries a reply reference only when the turn's answer has a public part.
    """
    if claude.origin != "harness" or claude.input_keys:
        raise ValueError("The record does not describe a turn of the CLI's own")
    body = public_reply_blocks(
        (read_host_reply(config.provider_home, config.workspace, claude),),
        "prefix",
    )
    ref = claude.model_dump_json()
    return HostTurnResult(
        harness="claude_code",
        session_id=claude.session_id,
        provider_turn_id=claude.turn_id,
        evidence_ref=ref,
        reply_ref=ref if body is not None else None,
        reply_mode="prefix",
    )


def cli_turn_usage(
    config: HostHarnessConfig, result: HostTurnResult, prices: PriceBook, *, now: datetime
) -> tuple[HostUsageRow, ...]:
    """The model calls of a turn the CLI ran by itself, read from its record proof.

    Their `turn_inbox_id` is filled in when the turn is placed (`record_cli_turn`). Unreadable
    usage is logged and yields no rows: it never keeps the turn off the timeline.
    """
    try:
        return extract_provider_turn_usage(
            home=config.provider_home,
            workspace=config.workspace,
            result=result,
            inbox_id=0,
            fallback_model=config.model,
            fallback_time=now,
            prices=prices,
        )
    except (OSError, RuntimeError, ValueError):
        logger.opt(exception=True).warning("The usage of a CLI turn could not be read")
        return ()


def agy_turn_result(home: Path, own: AgyBackgroundRecord) -> HostTurnResult:
    """The result of a turn Antigravity ran by itself, from its record proof."""
    body = public_reply_blocks((read_agy_background_reply(home, own),), own.reply_mode or "naive")
    ref = own.model_dump_json()
    return HostTurnResult(
        harness="antigravity",
        session_id=own.session_id,
        provider_turn_id=own.turn_id,
        evidence_ref=ref,
        reply_ref=ref if body is not None else None,
        reply_mode=own.reply_mode,
    )


def read_external_reply_blocks(
    provider_home: Path, workspace: Path, result: HostTurnResult
) -> tuple[str, ...]:
    if result.harness == "codex":
        codex = CodexHostRecord.model_validate_json(result.evidence_ref)
        check_identity(result, codex.session_id, codex.turn_id)
        return (read_codex_host_reply(provider_home, codex),)
    if result.harness == "antigravity" and result.provider_turn_id.startswith(AGY_BACKGROUND_TURN):
        own = AgyBackgroundRecord.model_validate_json(result.evidence_ref)
        check_identity(result, own.session_id, own.turn_id)
        return (read_agy_background_reply(provider_home, own),)
    if result.harness == "antigravity":
        agy = AgyHostRecord.model_validate_json(result.evidence_ref)
        check_identity(result, agy.session_id, agy.turn_id)
        if agy.provider_status != result.provider_status:
            raise RuntimeError("Antigravity provider stop disagrees with its provider evidence")
        return read_agy_reply_blocks(provider_home, agy)
    if result.harness != "claude_code":
        raise ValueError("The turn does not carry an external provider record")
    claude = ClaudeHostRecord.model_validate_json(result.evidence_ref)
    check_identity(result, claude.session_id, claude.turn_id)
    return (read_host_reply(provider_home, workspace, claude),)


def check_identity(result: HostTurnResult, session_id: str, turn_id: str) -> None:
    if (session_id, turn_id) != (result.session_id, result.provider_turn_id):
        raise RuntimeError("The provider reply reference names a different turn")
