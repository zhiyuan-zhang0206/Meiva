# meiva:note
# What `meiva.self` decides before it acts, over values its facade read: whether the harness may take a lifecycle
# action and what a compaction reports. The facade (`meiva/self/__init__.py`) reads the bound context, the
# database row, runs the SQL `plans.py` returns and publishes the wake; these
# functions only choose.
# meiva:link meiva/self/README.md

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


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
