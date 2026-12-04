import asyncio
from collections.abc import Callable, Mapping, Sequence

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
from base.lm.harness.session.transcript.entries import AgentText, HumanInput, ToolCall
from base.lm.harness.session.transcript.record_file import BLOCK_BYTES, FileRow, RecordFile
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


RECORD_OUTPUT_SCAN_BYTES = 4 * 1024 * 1024


def _has_recorded_output(entry: object) -> bool:
    return bool(entry.text.strip()) if isinstance(entry, AgentText) else isinstance(entry, ToolCall)


def _scan_block_for_output(
    entries: Sequence[object],
    remaining: set[str],
    wire_to_key: Mapping[str, str],
    answered: set[str],
    *,
    saw_output: bool,
) -> bool:
    for entry in reversed(entries):
        if _has_recorded_output(entry):
            saw_output = True
        elif isinstance(entry, HumanInput) and entry.wire_id in remaining:
            if saw_output:
                answered.add(wire_to_key[entry.wire_id])
            remaining.remove(entry.wire_id)
            if not remaining:
                break
    return saw_output


def scan_output_keys(
    file: RecordFile,
    wire_to_key: Mapping[str, str],
    read_entries: Callable[[Sequence[FileRow]], Sequence[object]],
    *,
    max_scan_bytes: int,
) -> frozenset[str]:
    if not wire_to_key:
        return frozenset()
    remaining, answered = set(wire_to_key), set[str]()
    cursor = file.complete_end()
    floor, saw_output = max(0, cursor - max_scan_bytes), False
    while cursor > floor and remaining:
        block = file.rows_before(cursor, want=BLOCK_BYTES)
        if block.start >= cursor:
            break
        if block.rows:
            entries = read_entries(block.rows)
            saw_output = _scan_block_for_output(
                entries, remaining, wire_to_key, answered, saw_output=saw_output
            )
        cursor = block.start
    return frozenset(answered)
