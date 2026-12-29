from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from base.api_contracts.runtime.agent.agent_contract import Harness
from base.lm.harness.antigravity.transcript import window as antigravity
from base.lm.harness.claude.transcript import window as claude
from base.lm.harness.codex.transcript import window as codex
from base.lm.harness.session.transcript.entries import AnyEntry
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows

# meiva:note
# What differs between the CLIs whose record rows are projected, chosen by the harness: how the id we sent an input
# with is spelled in the record and how a run of rows is read into entries. A harness without a CLI record is refused.
# meiva:link base/lm/harness/docs/transcript-projection.md


class EntryReader(Protocol):
    def entries(self, rows: Sequence[FileRow]) -> tuple[AnyEntry, ...]: ...


def entry_reader(harness: str, unread: UnreadRows) -> EntryReader:
    match Harness(harness):
        case Harness.CLAUDE_CODE:
            return claude.EntryParser(unread)
        case Harness.CODEX:
            return codex.EntryParser(unread)
        case Harness.ANTIGRAVITY:
            return antigravity.EntryParser(unread)
        case other:
            raise ValueError(f"the timeline of harness {other.value!r} is not read from its record")


def wire_id(harness: str, key: str) -> str:
    match Harness(harness):
        case Harness.CLAUDE_CODE:
            return claude.wire_id(key)
        case Harness.CODEX:
            return codex.wire_id(key)
        case Harness.ANTIGRAVITY:
            return antigravity.wire_id(key)
        case other:
            raise ValueError(f"the timeline of harness {other.value!r} is not read from its record")
