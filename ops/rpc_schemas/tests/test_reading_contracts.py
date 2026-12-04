from __future__ import annotations

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from ops.rpc_schemas import HarnessTimelineReadRequest, HarnessTimelineWindow


class StrictOldRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: int
    harness: str
    limit: int
    before: int | None
    explicit_visibility: bool
    delivery_mode: str | None


@pytest.mark.parametrize("before", [None, 100])
def test_ordinary_wire_is_consumed_by_a_strict_old_reader(before: int | None) -> None:
    request = HarnessTimelineReadRequest(
        agent_id=42,
        harness="codex",
        limit=50,
        before=before,
        explicit_visibility=False,
        delivery_mode=None,
    )
    wire = request.wire_payload()
    old = StrictOldRequest.model_validate(wire)
    assert old.before == before and old.delivery_mode is None
    assert not {
        "anchor_item_id",
        "floor",
        "session_id",
    }.intersection(wire)
    response = HarnessTimelineWindow(items=[], has_more=False, size=0).model_dump(mode="json")
    assert response == {
        "items": [],
        "has_more": False,
        "size": 0,
        "anchor_item_id": None,
        "anchor_applied": False,
    }


def test_mixed_window_selectors_fail_at_the_typed_boundary() -> None:
    with pytest.raises(ValidationError):
        HarnessTimelineReadRequest(
            agent_id=42,
            harness="codex",
            limit=50,
            before=1,
            anchor_item_id="h0.0",
            explicit_visibility=False,
            delivery_mode=None,
        )


def test_a_floor_and_a_session_are_sent_only_when_asked_for() -> None:
    request = HarnessTimelineReadRequest(
        agent_id=42,
        harness="codex",
        limit=50,
        before=900,
        floor=100,
        session_id="s-1",
        explicit_visibility=False,
        delivery_mode=None,
    )
    assert (request.wire_payload()["floor"], request.wire_payload()["session_id"]) == (100, "s-1")


@pytest.mark.parametrize(
    "fields", [{"before": 50, "floor": 100}, {"anchor_item_id": "h5.0", "floor": 1}]
)
def test_a_floor_applies_only_to_a_window_that_ends_above_it(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        HarnessTimelineReadRequest.model_validate(
            {
                "agent_id": 42,
                "harness": "codex",
                "limit": 50,
                "explicit_visibility": False,
                "delivery_mode": None,
                **fields,
            }
        )
