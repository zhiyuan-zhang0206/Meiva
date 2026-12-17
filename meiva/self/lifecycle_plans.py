# meiva:note
# What `meiva.self` decides before it acts, over values its facade read: whether the harness may take a lifecycle
# action and what a compaction reports. The facade (`meiva/self/__init__.py`) reads the bound context, the
# database row, runs the SQL `plans.py` returns and publishes the wake; these
# functions only choose.
# meiva:link meiva/self/README.md

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from meiva.sdk_surface.pure.caller.identity_plan import native_harness_refusal


# meiva:note
# The refusal the harness stored for the agent earns for `action`, given the row the lookup of
# `agents_meta.harness` returned (None when the agent has no row, then nothing is refused).
def stored_harness_refusal(action: str, row: tuple[object, ...] | None) -> str | None:
    if row is None:
        return None
    return native_harness_refusal(str(row[0]), action)


# meiva:note
# What a compaction says about itself: the payload of its audit fact and the content of the live
# request the frontend shows. Both name the summary's length only, never its text.
@dataclass(frozen=True, slots=True)
class CompactNotice:
    audit_payload: Mapping[str, object]
    request_content: str


def compact_notice(summary: str) -> CompactNotice:
    return CompactNotice(
        audit_payload={"compact_kind": "summary", "length": len(summary)},
        request_content=f"[compact requested, {len(summary)} chars]",
    )
