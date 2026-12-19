"""Legacy HostTurnResult record reads kept for the live legacy turn fallback until S9.6.

The live delivery loop projects record observations instead and never constructs a turn proof.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from uuid import UUID

from base.agents.history.timeline_item import TimelineItem
from base.clock import Clock
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalWrites,
    public_reply,
    public_reply_blocks,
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
    read_codex_input_timestamp,
    read_codex_reply_with_work,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import (
    HostHarnessConfig,
)

from .host_record import check_identity, read_external_reply_blocks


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
