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
# The harness facts a lifecycle action is judged on: the harness the bound context names ("meiva"
# when none is bound), whether an SDK capture owner holds a live handle (an external harness
# session is attached) and the harness that session registered, as the registration holds it.
@dataclass(frozen=True, slots=True)
class HarnessFacts:
    context_harness: str
    capture_attached: bool
    capture_registered_harness: str | None


# meiva:note
# The refusal an external harness earns for `action` (compact and attach belong to the
# native harness), checked first on the context's harness, then on the attached capture's, which
# is "external" when its registration names none. None when the action may go ahead.
def harness_refusal(action: str, facts: HarnessFacts) -> str | None:
    refused = native_harness_refusal(facts.context_harness, action)
    if refused is not None or not facts.capture_attached:
        return refused
    return native_harness_refusal(facts.capture_registered_harness or "external", action)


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
