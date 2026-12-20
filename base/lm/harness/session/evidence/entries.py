from __future__ import annotations

from collections.abc import Iterable

from base.lm.harness.session.transcript.entries import AgentText, AnyEntry, ToolCall


def output_key(entries: Iterable[AnyEntry]) -> str | None:
    for entry in entries:
        if isinstance(entry, ToolCall) or (
            isinstance(entry, AgentText) and entry.complete and entry.text.strip()
        ):
            return entry.key
    return None
