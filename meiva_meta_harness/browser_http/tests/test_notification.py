from __future__ import annotations

import json
from pathlib import Path
from typing import cast
from uuid import UUID

import pytest
from pydantic import BaseModel, ValidationError

from meiva_meta_harness.browser_http.notification_wire import (
    Notification,
    NotificationKind,
    NotificationSnapshot,
    question_tag,
    unread_tag,
)

_MAX_SAFE_ALIAS = 9_007_199_254_740_991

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
    raw = json.dumps({"notifications": list(notifications), "unavailable_hosts": []})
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


_ASTRA_SUBJECT = "🚀" * 600


def _long_alias_both() -> tuple[dict[str, object], dict[str, object]]:
    question = _notification(
        tag=question_tag(_AGENT_B, 31),
        kind="question",
        agent=_AGENT_B,
        alias=_MAX_SAFE_ALIAS,
        subject="Deploy now?",
        body="#12",
    )
    unread = _notification(
        tag=unread_tag(_AGENT_B),
        kind="unread",
        agent=_AGENT_B,
        alias=_MAX_SAFE_ALIAS,
        subject="#12",
        body="Built the report",
    )
    return question, unread


def _snapshots() -> dict[str, dict[str, object]]:
    question_a = _question_a()
    unread_a = _unread_a()
    long_alias_question, long_alias_unread = _long_alias_both()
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
        "unicode_astral_subject": _snapshot(
            _notification(
                tag=unread_tag(_AGENT_B),
                kind="unread",
                agent=_AGENT_B,
                alias=None,
                subject=_ASTRA_SUBJECT,
                body="🚀 Built the **report**",
            )
        ),
        "long_alias_both_kinds": _snapshot(long_alias_question, long_alias_unread),
        "two_agents": _snapshot(question_a, _unread_b("#12", "Other agent output")),
    }


def _viewing() -> list[dict[str, object]]:
    return [
        {"name": "visible_focused", "visible": True, "focused": True, "viewing": True},
        {"name": "visible_unfocused", "visible": True, "focused": False, "viewing": False},
        {"name": "hidden_focused", "visible": False, "focused": True, "viewing": False},
        {"name": "hidden_unfocused", "visible": False, "focused": False, "viewing": False},
    ]


def _android_click(pending_clicks: list[dict[str, object]]) -> dict[str, object]:
    pending_keys = list(cast(dict[str, object], pending_clicks[0]["pending"]).keys())
    return {
        "preferences_name": "meiva.notification_clicks",
        "notification_id_extra": "NotificationId",
        "payload_separator": "\n",
        "pending_keys": pending_keys,
        "id_key": "id",
        "remember_command": "remember",
        "resolve_command": "resolve",
        "forget_command": "forget",
        "take_pending_command": "takePendingClick",
        "max_stored_payloads": 64,
    }


def _invalid_snapshots() -> list[dict[str, object]]:
    question_a = _question_a()
    unread_a = _unread_a()
    unread_b = _unread_b("#12", None)
    return [
        {
            "name": "duplicate_tag",
            "schema_rejects": True,
            "snapshot": {
                "unavailable_hosts": [],
                "notifications": [
                    question_a,
                    {**question_a, "subject": "Deploy now? Again"},
                ],
            },
        },
        {
            "name": "unsorted_tags",
            "schema_rejects": True,
            "snapshot": {"unavailable_hosts": [], "notifications": [unread_a, question_a]},
        },
        {
            "name": "unknown_kind",
            "schema_rejects": True,
            "snapshot": {
                "unavailable_hosts": [],
                "notifications": [{**unread_b, "kind": "notice"}],
            },
        },
        {
            "name": "bad_uuid",
            "schema_rejects": True,
            "snapshot": {
                "unavailable_hosts": [],
                "notifications": [{**unread_b, "agent": "0190a000-0000-4000-8000-000000000001"}],
            },
        },
        {
            "name": "empty_tag",
            "schema_rejects": True,
            "snapshot": {"unavailable_hosts": [], "notifications": [{**unread_b, "tag": ""}]},
        },
        {
            "name": "astral_subject_too_long",
            "schema_rejects": True,
            "snapshot": {
                "unavailable_hosts": [],
                "notifications": [{**unread_b, "subject": "🚀" * 1025}],
            },
        },
        {
            "name": "alias_above_js_safe_integer",
            "schema_rejects": True,
            "snapshot": {
                "unavailable_hosts": [],
                "notifications": [{**unread_a, "alias": _MAX_SAFE_ALIAS + 1}],
            },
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
        scenario(
            "unicode_astral_subject_alerts_full_subject",
            [{"type": "snapshot", "snapshot": "unicode_astral_subject"}],
            [_alert(_calls(snapshots["unicode_astral_subject"])[str(unread_tag(_AGENT_B))])],
        ),
        scenario(
            "long_alias_url_suppresses_unread_but_not_question",
            [{"type": "snapshot", "snapshot": "long_alias_both_kinds"}],
            [_alert(_calls(snapshots["long_alias_both_kinds"])[str(question_tag(_AGENT_B, 31))])],
            initial=_state(search=f"?agent_id={_MAX_SAFE_ALIAS}"),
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
    pending_clicks = _pending_clicks()
    return {
        "snapshots": [{"name": name, "snapshot": snapshot} for name, snapshot in snapshots.items()],
        "invalid_snapshots": _invalid_snapshots(),
        "viewing": _viewing(),
        "reconciliation": _reconciliation(snapshots),
        "pending_clicks": pending_clicks,
        "android_click": _android_click(pending_clicks),
    }


def render_fixture() -> str:
    return json.dumps(build_fixture(), indent=2, ensure_ascii=False) + "\n"


class _SnapshotCase(BaseModel):
    name: str
    snapshot: dict[str, object]


class _InvalidSnapshotCase(_SnapshotCase):
    schema_rejects: bool


class _ViewingCase(BaseModel):
    name: str
    visible: bool
    focused: bool
    viewing: bool


class _Fixture(BaseModel):
    snapshots: list[_SnapshotCase]
    invalid_snapshots: list[_InvalidSnapshotCase]
    viewing: list[_ViewingCase]
    reconciliation: list[dict[str, object]]
    pending_clicks: list[dict[str, object]]
    android_click: dict[str, object]


def _fixture_cases() -> _Fixture:
    return _Fixture.model_validate_json(_FIXTURE.read_text(encoding="utf-8"))


def test_the_shared_fixture_is_fresh_from_the_contract() -> None:
    assert _FIXTURE.read_text(encoding="utf-8") == render_fixture()


def test_the_android_click_contract_pins_the_pending_payload_keys() -> None:
    fixture = _fixture_cases()
    assert fixture.android_click["pending_keys"] == ["tag", "agent"]
    for case in fixture.pending_clicks:
        pending = cast(dict[str, object], case["pending"])
        assert list(pending) == fixture.android_click["pending_keys"]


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
            json.dumps({"notifications": [question, question], "unavailable_hosts": []})
        )
    with pytest.raises(ValidationError, match="sorted"):
        _ = NotificationSnapshot.model_validate_json(
            json.dumps({"notifications": [unread, question], "unavailable_hosts": []})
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
                "unavailable_hosts": [],
                "notifications": [
                    _notification(
                        tag=question_tag(_AGENT_B, 32),
                        kind="question",
                        agent=_AGENT_B,
                        alias=None,
                        subject=_LONG_SUBJECT,
                        body="#12",
                    )
                ],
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


def test_long_alias_is_bounded_by_the_javascript_safe_integer() -> None:
    accepted = Notification.model_validate_json(
        json.dumps(
            _notification(
                tag=unread_tag(_AGENT_A),
                kind="unread",
                agent=_AGENT_A,
                alias=_MAX_SAFE_ALIAS,
                subject="Builder",
                body=None,
            )
        )
    )
    assert accepted.alias == _MAX_SAFE_ALIAS
    with pytest.raises(ValidationError):
        _ = Notification.model_validate_json(
            json.dumps(
                _notification(
                    tag=unread_tag(_AGENT_A),
                    kind="unread",
                    agent=_AGENT_A,
                    alias=_MAX_SAFE_ALIAS + 1,
                    subject="Builder",
                    body=None,
                )
            )
        )
