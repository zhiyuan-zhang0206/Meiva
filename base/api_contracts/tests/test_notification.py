from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import BaseModel, ValidationError

from base.api_contracts.notification import (
    Notification,
    NotificationKind,
    NotificationSnapshot,
    question_tag,
    unread_tag,
)

_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "notifications.json"
_AGENT_A = UUID("0190a000-0000-7000-8000-000000000001")
_AGENT_B = UUID("0190a000-0000-7000-8000-000000000002")
_LONG_SUBJECT = "Q" * 1000


def _notification(
    *,
    tag: str,
    kind: NotificationKind,
    agent: UUID,
    alias: int | None,
    subject: str,
    body: str | None,
) -> dict[str, object]:
    return Notification(
        tag=tag,
        kind=kind,
        agent=agent,
        alias=alias,
        subject=subject,
        body=body,
    ).model_dump(mode="json")


def _snapshot(*notifications: dict[str, object]) -> dict[str, object]:
    raw = json.dumps({"notifications": list(notifications)})
    return NotificationSnapshot.model_validate_json(raw).model_dump(mode="json")


def _unread_a(subject: str = "Builder", body: str | None = "Built the report") -> dict[str, object]:
    return _notification(
        tag=unread_tag(_AGENT_A),
        kind="unread",
        agent=_AGENT_A,
        alias=7,
        subject=subject,
        body=body,
    )


def _question_a() -> dict[str, object]:
    return _notification(
        tag=question_tag(_AGENT_A, 31),
        kind="question",
        agent=_AGENT_A,
        alias=7,
        subject="Deploy now?",
        body="Builder",
    )


def _unread_b(label: str, body: str | None) -> dict[str, object]:
    return _notification(
        tag=unread_tag(_AGENT_B),
        kind="unread",
        agent=_AGENT_B,
        alias=None,
        subject=label,
        body=body,
    )


def _snapshots() -> dict[str, dict[str, object]]:
    question_a = _question_a()
    unread_a = _unread_a()
    return {
        "empty": _snapshot(),
        "unread_with_alias": _snapshot(unread_a),
        "unread_without_alias_or_body": _snapshot(_unread_b("#12", None)),
        "question": _snapshot(question_a),
        "both_kinds": _snapshot(question_a, unread_a),
        "both_kinds_updated": _snapshot(question_a, _unread_a(body="Built the report and tests")),
        "long_question_title": _snapshot(
            _notification(
                tag=question_tag(_AGENT_B, 32),
                kind="question",
                agent=_AGENT_B,
                alias=None,
                subject=_LONG_SUBJECT,
                body="#12",
            )
        ),
        "two_agents": _snapshot(question_a, _unread_b("#12", "Other agent output")),
    }


def _invalid_snapshots() -> list[dict[str, object]]:
    question_a = _question_a()
    unread_a = _unread_a()
    unread_b = _unread_b("#12", None)
    return [
        {
            "name": "duplicate_tag",
            "schema_rejects": False,
            "snapshot": {
                "notifications": [
                    question_a,
                    {**question_a, "subject": "Deploy now? Again"},
                ]
            },
        },
        {
            "name": "unsorted_tags",
            "schema_rejects": False,
            "snapshot": {"notifications": [unread_a, question_a]},
        },
        {
            "name": "unknown_kind",
            "schema_rejects": True,
            "snapshot": {"notifications": [{**unread_b, "kind": "notice"}]},
        },
        {
            "name": "bad_uuid",
            "schema_rejects": True,
            "snapshot": {
                "notifications": [{**unread_b, "agent": "0190a000-0000-4000-8000-000000000001"}]
            },
        },
        {
            "name": "empty_tag",
            "schema_rejects": True,
            "snapshot": {"notifications": [{**unread_b, "tag": ""}]},
        },
    ]


def _calls(snapshot: dict[str, object]) -> dict[str, dict[str, object]]:
    parsed = NotificationSnapshot.model_validate_json(json.dumps(snapshot))
    return {item.tag: item.model_dump(mode="json") for item in parsed.notifications}


def _alert(notification: dict[str, object]) -> dict[str, object]:
    body = notification["body"]
    return {
        "mode": "alert",
        "agent": str(notification["agent"]),
        "tag": str(notification["tag"]),
        "title": str(notification["subject"]),
        "body": body if isinstance(body, str) else "",
    }


def _replace(notification: dict[str, object]) -> dict[str, object]:
    return {**_alert(notification), "mode": "replace"}


def _retract(notification: dict[str, object]) -> dict[str, object]:
    return {
        "mode": "retract",
        "agent": str(notification["agent"]),
        "tag": str(notification["tag"]),
        "title": "",
        "body": "",
    }


def _state(*, visible: bool = True, focused: bool = True, search: str = "") -> dict[str, object]:
    return {"visible": visible, "focused": focused, "search": search}


def _reconciliation(
    snapshots: dict[str, dict[str, object]],
) -> list[dict[str, object]]:
    both = _calls(snapshots["both_kinds"])
    updated = _calls(snapshots["both_kinds_updated"])
    question_a = both[str(question_tag(_AGENT_A, 31))]
    unread_a = both[str(unread_tag(_AGENT_A))]
    unread_a_updated = updated[str(unread_tag(_AGENT_A))]
    unread_b = _calls(snapshots["unread_without_alias_or_body"])[str(unread_tag(_AGENT_B))]
    long_question = next(iter(_calls(snapshots["long_question_title"]).values()))
    question_json: dict[str, object] = {"type": "snapshot", "snapshot": "both_kinds"}
    updated_json: dict[str, object] = {"type": "snapshot", "snapshot": "both_kinds_updated"}
    empty_json: dict[str, object] = {"type": "snapshot", "snapshot": "empty"}

    def scenario(
        name: str,
        events: list[dict[str, object]],
        expected: list[dict[str, object]],
        *,
        initial: dict[str, object] | None = None,
    ) -> dict[str, object]:
        return {
            "name": name,
            "initial": initial if initial is not None else _state(),
            "events": events,
            "expected_calls": expected,
        }

    viewing_alias = _state(search="?agent_id=7")
    viewing_uuid = _state(search=f"?agent_id={_AGENT_A}")
    return [
        scenario(
            "first_snapshot_alerts_question_and_unread",
            [question_json],
            [_alert(question_a), _alert(unread_a)],
        ),
        scenario(
            "later_output_replaces_unread_without_sound",
            [question_json, updated_json],
            [_alert(question_a), _alert(unread_a), _replace(unread_a_updated)],
        ),
        scenario(
            "identical_snapshot_makes_no_native_calls",
            [question_json, question_json],
            [_alert(question_a), _alert(unread_a)],
        ),
        scenario(
            "empty_snapshot_retracts_every_presented_notification",
            [question_json, empty_json],
            [_alert(question_a), _alert(unread_a), _retract(question_a), _retract(unread_a)],
        ),
        scenario(
            "alias_url_suppresses_unread_but_not_question",
            [question_json],
            [_alert(question_a)],
            initial=viewing_alias,
        ),
        scenario(
            "uuid_url_suppresses_unread_but_not_question",
            [question_json],
            [_alert(question_a)],
            initial=viewing_uuid,
        ),
        scenario(
            "another_agent_open_still_notifies",
            [question_json],
            [_alert(question_a), _alert(unread_a)],
            initial=_state(search="?agent_id=8"),
        ),
        scenario(
            "invalid_agent_id_is_not_viewing",
            [question_json],
            [_alert(question_a), _alert(unread_a)],
            initial=_state(search="?agent_id=unknown"),
        ),
        scenario(
            "multiple_agent_ids_are_not_viewing",
            [question_json],
            [_alert(question_a), _alert(unread_a)],
            initial=_state(search="?agent_id=7&agent_id=7"),
        ),
        scenario(
            "visible_but_unfocused_still_notifies",
            [question_json],
            [_alert(question_a), _alert(unread_a)],
            initial=_state(focused=False, search="?agent_id=7"),
        ),
        scenario(
            "background_window_still_notifies",
            [question_json],
            [_alert(question_a), _alert(unread_a)],
            initial=_state(visible=False, focused=False, search="?agent_id=7"),
        ),
        scenario(
            "suppressed_unread_alerts_when_focus_leaves_the_agent",
            [question_json, {"type": "state", **_state(focused=False, search="?agent_id=7")}],
            [_alert(question_a), _alert(unread_a)],
            initial=viewing_alias,
        ),
        scenario(
            "suppressed_unread_alerts_when_view_switches_agent",
            [question_json, {"type": "state", **_state(search="?agent_id=8")}],
            [_alert(question_a), _alert(unread_a)],
            initial=viewing_alias,
        ),
        scenario(
            "focusing_viewed_agent_retracts_presented_unread",
            [question_json, {"type": "state", **_state(search="?agent_id=7")}],
            [_alert(question_a), _alert(unread_a), _retract(unread_a)],
            initial=_state(),
        ),
        scenario(
            "unread_without_body_alerts_with_empty_body",
            [{"type": "snapshot", "snapshot": "unread_without_alias_or_body"}],
            [_alert(unread_b)],
        ),
        scenario(
            "long_question_title_alerts_full_subject",
            [{"type": "snapshot", "snapshot": "long_question_title"}],
            [_alert(long_question)],
        ),
    ]


def _pending_clicks() -> list[dict[str, object]]:
    return [
        {
            "name": "older_question_tap_opens_its_agent",
            "snapshot": "two_agents",
            "timing": "after_snapshot",
            "pending": {"tag": question_tag(_AGENT_A, 31), "agent": str(_AGENT_A)},
            "expected_path": f"/?agent_id={_AGENT_A}",
        },
        {
            "name": "unread_tap_opens_its_agent",
            "snapshot": "two_agents",
            "timing": "after_snapshot",
            "pending": {"tag": unread_tag(_AGENT_B), "agent": str(_AGENT_B)},
            "expected_path": f"/?agent_id={_AGENT_B}",
        },
        {
            "name": "cold_launch_waits_for_first_snapshot",
            "snapshot": "two_agents",
            "timing": "before_snapshot",
            "pending": {"tag": unread_tag(_AGENT_B), "agent": str(_AGENT_B)},
            "expected_path": f"/?agent_id={_AGENT_B}",
        },
        {
            "name": "stale_tap_uses_payload_agent",
            "snapshot": "empty",
            "timing": "after_snapshot",
            "pending": {"tag": question_tag(_AGENT_A, 31), "agent": str(_AGENT_A)},
            "expected_path": f"/?agent_id={_AGENT_A}",
        },
    ]


def build_fixture() -> dict[str, object]:
    snapshots = _snapshots()
    return {
        "snapshots": [{"name": name, "snapshot": snapshot} for name, snapshot in snapshots.items()],
        "invalid_snapshots": _invalid_snapshots(),
        "reconciliation": _reconciliation(snapshots),
        "pending_clicks": _pending_clicks(),
    }


def render_fixture() -> str:
    return json.dumps(build_fixture(), indent=2, ensure_ascii=False) + "\n"


class _SnapshotCase(BaseModel):
    name: str
    snapshot: dict[str, object]


class _InvalidSnapshotCase(_SnapshotCase):
    schema_rejects: bool


class _Fixture(BaseModel):
    snapshots: list[_SnapshotCase]
    invalid_snapshots: list[_InvalidSnapshotCase]
    reconciliation: list[dict[str, object]]
    pending_clicks: list[dict[str, object]]


def _fixture_cases() -> _Fixture:
    return _Fixture.model_validate_json(_FIXTURE.read_text(encoding="utf-8"))


def test_the_shared_fixture_is_fresh_from_the_contract() -> None:
    assert _FIXTURE.read_text(encoding="utf-8") == render_fixture()


def test_valid_fixture_snapshots_round_trip_through_the_owner_model() -> None:
    for case in _fixture_cases().snapshots:
        raw = json.dumps(case.snapshot)
        snapshot = NotificationSnapshot.model_validate_json(raw)
        assert snapshot.model_dump(mode="json") == case.snapshot


def test_fixture_invalid_snapshots_are_rejected_by_the_owner_model() -> None:
    for case in _fixture_cases().invalid_snapshots:
        with pytest.raises(ValidationError):
            _ = NotificationSnapshot.model_validate_json(json.dumps(case.snapshot))


def test_snapshot_tags_are_unique_and_sorted() -> None:
    question = _question_a()
    unread = _unread_a()
    with pytest.raises(ValidationError, match="unique"):
        _ = NotificationSnapshot.model_validate_json(
            json.dumps({"notifications": [question, question]})
        )
    with pytest.raises(ValidationError, match="sorted"):
        _ = NotificationSnapshot.model_validate_json(
            json.dumps({"notifications": [unread, question]})
        )


def test_notification_models_reject_bad_shapes_and_bounds() -> None:
    valid = _unread_a()
    invalid: list[dict[str, object]] = [
        {**valid, "extra": True},
        {**valid, "subject": ""},
        {**valid, "subject": "s" * 1025},
        {**valid, "body": "b" * 1025},
        {**valid, "tag": "t" * 129},
        {**valid, "alias": 0},
        {key: value for key, value in valid.items() if key != "body"},
    ]
    for case in invalid:
        with pytest.raises(ValidationError):
            _ = Notification.model_validate_json(json.dumps(case))


def test_long_question_title_and_null_alias_are_accepted() -> None:
    snapshot = NotificationSnapshot.model_validate_json(
        json.dumps(
            {
                "notifications": [
                    _notification(
                        tag=question_tag(_AGENT_B, 32),
                        kind="question",
                        agent=_AGENT_B,
                        alias=None,
                        subject=_LONG_SUBJECT,
                        body="#12",
                    )
                ]
            }
        )
    )
    notification = snapshot.notifications[0]
    assert notification.alias is None
    assert notification.subject == _LONG_SUBJECT


def test_tag_builders_are_the_single_tag_owner() -> None:
    assert unread_tag(_AGENT_A) == f"unread:{_AGENT_A}"
    assert question_tag(_AGENT_A, 31) == f"question:{_AGENT_A}:31"
    assert question_tag(_AGENT_A, 31) != question_tag(_AGENT_A, 32)
