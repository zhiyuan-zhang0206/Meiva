# meiva:note
# The key an inbox row is handed to an external harness under. The harness records an input by an id
# derived from this key (`base/lm/harness/claude/delivery.py::key_uuid`), and the key is how a later
# process finds the row in that record again (reconciliation, the timeline projection).
#
# One rule: a row is never handed over again under a key the harness has already recorded. Claude
# Code drops a user message whose uuid is already in its session without a word: it echoes the
# message back and then runs no turn and sends no result (2026-11-19, an earlier task: rows a quota abort
# returned to the queue were handed to the resumed CLI under their old key, the CLI dropped them,
# the foreground waited for a turn that never came, and every message behind them was stuck). A row
# a halted turn handed back (`HANDBACK_COUNT_FIELD`, counted once per handback) is therefore handed
# over under a key that names the count. Hosted retry keys include the previous submission
# watermark. This keeps the hook preparation receipt reusable and prevents a delayed frame from
# acknowledging a newer send of the same logical input.
#
# A handed-back row keeps every key it was handed over under (`HANDED_KEYS_FIELD`), so the harness's
# record, which holds the earlier handovers too, still finds the row under each of them
# (`handed_input_keys`, read by the timeline projection).
#
# A batch handed over as one input is named by its group key (`INPUT_KEY_FIELD`), written on the
# claimed rows when the batch is handed over and removed whenever its rows go back to the queue. It
# names an input already handed over, so it is read only to find that input again
# (`recorded_input_key`), never to hand a row over (`row_input_key`).
# meiva:link base/lm/harness/docs/delivery.md

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from base.host.boundary.json_values import is_object_dict, is_object_list

INPUT_KEY_FIELD: Final = "harness_input_key"

# meiva:note
# The payload key counting the halted harness turns a row was handed to and handed back from (a
# quota exhaustion, a stalled turn). The stored name predates the stall abort; rows already in the
# queue carry it, so it is kept.
HANDBACK_COUNT_FIELD: Final = "harness_quota_retries"


# meiva:note
# The payload key listing the keys a row was handed over under before it was handed back, oldest first.
HANDED_KEYS_FIELD: Final = "harness_handed_keys"


def _handback_count(payload: Mapping[str, object] | None) -> int:
    raw = payload.get(HANDBACK_COUNT_FIELD) if payload else None
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return max(raw, 0)
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    return 0


# meiva:note
# The key a row is handed over under when it is handed over on its own or names the batch it leads.
def row_input_key(row_id: int, payload: Mapping[str, object] | None) -> str:
    count = _handback_count(payload)
    return f"inbound-{row_id}" if count == 0 else f"inbound-{row_id}-handback-{count}"


# meiva:note
# The key of the input a claimed or settled row was handed over in: its batch's group key when it rode
# in one, its own key otherwise.
def recorded_input_key(row_id: int, payload: Mapping[str, object] | None) -> str:
    grouped = payload.get(INPUT_KEY_FIELD) if payload else None
    if isinstance(grouped, str) and grouped:
        return grouped
    return row_input_key(row_id, payload)


# meiva:note
# Every key the harness may have recorded the row under: the keys of the handovers before each
# handback, then the key of its latest handover.
def handed_input_keys(row_id: int, payload: Mapping[str, object] | None) -> tuple[str, ...]:
    earlier = payload.get(HANDED_KEYS_FIELD) if payload else None
    keys = [key for key in earlier if isinstance(key, str)] if is_object_list(earlier) else []
    return tuple(dict.fromkeys((*keys, recorded_input_key(row_id, payload))))


# meiva:link agent/graph/docs/harness-foreground.md
EXTERNAL_ACCEPTED_INPUTS: Final = "external_accepted_inputs"
INPUT_WATERMARK_FIELD: Final = "external_input_watermark"
_RETRY_SUFFIX = ":retry:"


def external_wire_input_key(row_id: int, payload: Mapping[str, object] | None) -> str:
    key = row_input_key(row_id, payload)
    previous = (
        payload.get(INPUT_WATERMARK_FIELD)
        if payload and EXTERNAL_ACCEPTED_INPUTS in payload
        else None
    )
    if isinstance(previous, int) and not isinstance(previous, bool) and previous > 0:
        return f"{key}{_RETRY_SUFFIX}{previous}"
    return key


def external_preparation_key(key: str) -> str:
    logical, retry, watermark = key.rpartition(_RETRY_SUFFIX)
    if retry and logical.startswith("inbound-") and watermark.isascii() and watermark.isdecimal():
        return logical
    return key


def external_input_is_confirmed(
    payload: Mapping[str, object] | None, key: str, epoch: int | None
) -> bool:
    accepted = payload.get(EXTERNAL_ACCEPTED_INPUTS) if payload else None
    if not is_object_dict(accepted) or key not in accepted:
        return False
    stored = accepted[key]
    if epoch is None:
        return stored is None
    return isinstance(stored, int) and not isinstance(stored, bool) and stored == epoch
