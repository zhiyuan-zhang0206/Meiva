import asyncio
from collections.abc import Sequence

from base.agents.context import MeivaContext
from base.agents.history.transcript_timeline.record.harness import session_file
from base.api_contracts.agent_contract import Harness
from base.lm.harness.antigravity.reconciliation.output_evidence import inspect_antigravity
from base.lm.harness.claude.transcript.output_evidence import inspect_claude
from base.lm.harness.codex.transcript.output_evidence import inspect_codex
from base.lm.harness.session.evidence.model import (
    Indeterminate,
    InputAttempt,
    OutputEvidence,
    RecordBinding,
)
from base.paths import workspace_dir

# meiva:link base/lm/harness/docs/input-output-evidence.md
OUTPUT_EVIDENCE_MAX_BYTES = 8 * 1024 * 1024


async def output_evidence(
    ctx: MeivaContext, agent_id: int, session: str | None, generation: int, keys: Sequence[str]
) -> dict[str, OutputEvidence]:
    if session is None:
        return dict.fromkeys(keys, Indeterminate("unreadable"))
    binding = RecordBinding(f"{ctx.harness.value}:{session}", session, generation)
    path = await asyncio.to_thread(
        session_file,
        ctx.harness.value,
        ctx.require_environ(),
        workspace_dir(agent_id, home=ctx.require_meiva_home()),
        session,
    )
    match ctx.harness:
        case Harness.CLAUDE_CODE:
            inspect = inspect_claude
        case Harness.CODEX:
            inspect = inspect_codex
        case Harness.ANTIGRAVITY:
            inspect = inspect_antigravity
        case Harness.MEIVA:
            raise ValueError("External output evidence requires a provider session")

    def inspect_all() -> dict[str, OutputEvidence]:
        return {
            key: inspect(
                path, InputAttempt(binding, key, key), max_bytes=OUTPUT_EVIDENCE_MAX_BYTES
            ).output
            for key in keys
        }

    return await asyncio.to_thread(inspect_all)
