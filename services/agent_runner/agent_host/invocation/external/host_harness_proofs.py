"""Legacy HostTurnResult proof reads kept for the still-unconverted operator and recovery paths.

The live delivery loop never constructs a turn proof; it projects record observations instead.
S9.4b/S9.5 delete these readers with the reconcile/settle routes and startup recovery.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from uuid import UUID

from base.agents.history.timeline_item import TimelineItem
from base.api_contracts.agent_contract import Harness
from base.clock import Clock
from base.lm.harness.claude.delivery import key_uuid
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalWrites,
    public_reply,
    public_reply_blocks,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    has_turn_schema,
    latest_turn,
    steered_turns,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnResult,
)
from services.agent_runner.agent_host.invocation.provider.agy_record import (
    AgyHostRecord,
    read_agy_input_timestamp,
    read_agy_reply_with_work,
)
from services.agent_runner.agent_host.invocation.provider.claude_record import (
    ClaudeHostRecord,
    read_claude_input_timestamp,
    read_claude_reply_with_work,
)
from services.agent_runner.agent_host.invocation.provider.codex_record import (
    CodexHostRecord,
    find_codex_input_turn,
    read_codex_input_timestamp,
    read_codex_reply_with_work,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import (
    HostHarnessConfig,
    HostHarnessOutcome,
)

from .host_record import (
    check_identity,
    read_external_reply_blocks,
    verified_result,
)


class HostHarnessProofs:
    """Legacy proof reads for one set of external harness profiles."""

    def __init__(
        self,
        configs: Mapping[UUID, HostHarnessConfig],
        writes: HostLocalWrites,
        *,
        clock: Clock,
    ) -> None:
        self._configs = dict(configs)
        self._writes = writes
        self._clock = clock

    def prove_startup_completion(
        self, agent: UUID, previous: HostTurnResult | None, input_key: str
    ) -> HostTurnResult | None:
        config = self._configs.get(agent)
        if config is None:
            return None
        prev = previous if previous and previous.harness == config.harness.value else None
        if config.harness is Harness.CLAUDE_CODE:
            sid = prev.session_id if prev is not None else key_uuid(f"host-session:{input_key}")
            return self.prove_reconciliation(agent, sid, None, input_key)
        if config.harness is Harness.CODEX and prev is not None:
            turn = find_codex_input_turn(config.provider_home, prev.session_id, input_key)
            return self.prove_reconciliation(agent, prev.session_id, turn, input_key)
        return None

    def prove_reconciliation(
        self, agent: UUID, session_id: str, provider_turn_id: str | None, input_key: str
    ) -> HostTurnResult:
        config = self._configs[agent]
        if config.harness not in (Harness.CODEX, Harness.CLAUDE_CODE):
            raise ValueError("This harness requires a retained live terminal witness")
        keys = self._reconciliation_keys(agent, input_key)
        outcome = HostHarnessOutcome(
            "completed", session_id, provider_turn_id=provider_turn_id, input_keys=keys
        )
        result = verified_result(config, outcome, input_key, recovery=True)
        if provider_turn_id is not None and result.provider_turn_id != provider_turn_id:
            raise ValueError("Provider record belongs to a different turn")
        return result

    def _reconciliation_keys(self, agent: UUID, input_key: str) -> tuple[str, ...]:
        with self._writes.local_turn_transaction(agent, write=False) as (conn, _):
            root = latest_turn(conn) if has_turn_schema(conn) else None
            if root is None or root.inbox_operation_id != input_key:
                return ()
            return (
                input_key,
                *(
                    turn.inbox_operation_id
                    for turn in steered_turns(conn, root.inbox_id)
                    if turn.inbox_operation_id != input_key
                ),
            )

    async def read_reply(self, agent: UUID, result: HostTurnResult) -> str:
        config = self._configs[agent]
        provider_home = config.record_provider_home(result.harness)
        if provider_home is None or result.reply_ref != result.evidence_ref:
            raise RuntimeError("The provider reply reference is inconsistent with the turn")
        blocks = await asyncio.to_thread(
            read_external_reply_blocks, provider_home, config.workspace, result
        )
        body = public_reply_blocks(blocks, result.reply_mode or "naive")
        if body is None:
            raise ValueError("Provider record does not carry a public reply")
        return body

    def read_input_timestamp(self, agent: UUID, result: HostTurnResult, key: str) -> str | None:
        config = self._configs.get(agent)
        if config is None:
            return None
        provider_home = config.record_provider_home(result.harness)
        if provider_home is None:
            return None
        if result.harness == "antigravity":
            agy = AgyHostRecord.model_validate_json(result.evidence_ref)
            check_identity(result, agy.session_id, agy.turn_id)
            if agy.provider_status != result.provider_status:
                return None
            return read_agy_input_timestamp(provider_home, agy, key)
        if result.harness == "codex":
            codex = CodexHostRecord.model_validate_json(result.evidence_ref)
            check_identity(result, codex.session_id, codex.turn_id)
            return read_codex_input_timestamp(provider_home, codex, key)
        claude = ClaudeHostRecord.model_validate_json(result.evidence_ref)
        check_identity(result, claude.session_id, claude.turn_id)
        return read_claude_input_timestamp(provider_home, config.workspace, claude, key)

    def read_work_steps(
        self, agent: UUID, result: HostTurnResult, inbox_operation_id: str
    ) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
        config = self._configs.get(agent)
        if config is None or result.reply_ref not in (None, result.evidence_ref):
            return None
        provider_home = config.record_provider_home(result.harness)
        if provider_home is None:
            return None

        def public_text(text: str) -> str | None:
            return public_reply(text, result.reply_mode or "naive")

        if result.harness == "codex":
            codex = CodexHostRecord.model_validate_json(result.evidence_ref)
            check_identity(result, codex.session_id, codex.turn_id)
            return read_codex_reply_with_work(
                provider_home, codex, inbox_operation_id, public_text=public_text
            )
        if result.harness == "antigravity":
            agy = AgyHostRecord.model_validate_json(result.evidence_ref)
            check_identity(result, agy.session_id, agy.turn_id)
            if agy.provider_status != result.provider_status:
                return None
            return read_agy_reply_with_work(
                provider_home,
                agy,
                inbox_operation_id,
                project_reply=lambda blocks: public_reply_blocks(
                    blocks, result.reply_mode or "naive"
                ),
            )
        if result.harness != "claude_code":
            return None
        claude = ClaudeHostRecord.model_validate_json(result.evidence_ref)
        check_identity(result, claude.session_id, claude.turn_id)
        return read_claude_reply_with_work(
            provider_home,
            config.workspace,
            claude,
            inbox_operation_id,
            public_text=public_text,
        )
