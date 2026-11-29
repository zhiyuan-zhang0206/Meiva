from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import pytest

from base.lm.harness.antigravity.reconciliation.queue_evidence import inspect_antigravity_queue
from base.lm.harness.antigravity.reconciliation.queue_files import queue_dir
from base.lm.harness.antigravity.reconciliation.tests.test_reconcile import home_with_queue
from base.lm.harness.session.evidence.model import Indeterminate, InputAttempt, RecordBinding
from base.lm.harness.session.evidence.record import json_object


def test_native_queue_payload_supports_adoption_independently_of_output(tmp_path: Path) -> None:
    session = "conversation-1"
    directory = queue_dir(home_with_queue(tmp_path), session)
    message_id = UUID("22222222-bbbb-4bbb-8bbb-222222222222")
    delivered_id = UUID("11111111-aaaa-4aaa-8aaa-111111111111")
    original = InputAttempt(RecordBinding("binding", session, 1), "original", "k-waiting")
    delivered = InputAttempt(RecordBinding("binding", session, 1), "delivered", "k-delivered")
    before = {entry.name: entry.read_bytes() for entry in directory.glob("*.json")}
    queued = inspect_antigravity_queue(directory, message_id, original, max_bytes=16_384)
    assert queued.delivery == "persisted_undelivered"
    assert queued.adoption is not None and queued.adoption.attempt == original
    assert queued.output == Indeterminate("ambiguous")
    confirmed = inspect_antigravity_queue(directory, delivered_id, delivered, max_bytes=16_384)
    assert confirmed.delivery == "in_context"
    assert confirmed.output == Indeterminate("ambiguous")
    assert confirmed.adoption is None
    assert {entry.name: entry.read_bytes() for entry in directory.glob("*.json")} == before


def test_queue_read_failure_and_wrong_key_never_support_adoption(tmp_path: Path) -> None:
    session = "conversation-1"
    directory = queue_dir(home_with_queue(tmp_path), session)
    message_id = UUID("22222222-bbbb-4bbb-8bbb-222222222222")
    original = InputAttempt(RecordBinding("binding", session, 1), "original", "different-key")
    wrong_key = inspect_antigravity_queue(directory, message_id, original, max_bytes=16_384)
    assert wrong_key.output == Indeterminate("ambiguous")
    assert wrong_key.adoption is None
    small = inspect_antigravity_queue(directory, message_id, original, max_bytes=1)
    assert small.output == Indeterminate("over_budget")
    _ = (directory / "read.json").write_bytes(b"{")
    bad_index = inspect_antigravity_queue(directory, message_id, original, max_bytes=16_384)
    assert bad_index.output == Indeterminate("unreadable")
    assert bad_index.adoption is None


def test_duplicate_key_in_delivered_and_waiting_files_defers_adoption(tmp_path: Path) -> None:
    session = "conversation-1"
    directory = queue_dir(home_with_queue(tmp_path), session)
    waiting = UUID("22222222-bbbb-4bbb-8bbb-222222222222")
    delivered = UUID("11111111-aaaa-4aaa-8aaa-111111111111")
    payload = json_object((directory / f"{waiting}.json").read_bytes())
    _ = (directory / f"{delivered}.json").write_text(json.dumps({**payload, "id": str(delivered)}))
    original = InputAttempt(RecordBinding("binding", session, 1), "original", "k-waiting")
    for message in (waiting, delivered):
        evidence = inspect_antigravity_queue(directory, message, original, max_bytes=16_384)
        assert evidence.delivery == "unknown"
        assert evidence.adoption is None
    partial = inspect_antigravity_queue(directory, waiting, original, max_bytes=450)
    assert partial.output == Indeterminate("over_budget")
    assert partial.adoption is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("recipient", "other-conversation"),
        ("id", "33333333-cccc-4ccc-8ccc-333333333333"),
        ("recipient", None),
        ("id", None),
    ],
)
def test_native_queue_identity_conflict_defers_adoption(
    tmp_path: Path, field: str, value: str | None
) -> None:
    session = "conversation-1"
    directory = queue_dir(home_with_queue(tmp_path), session)
    message_id = UUID("22222222-bbbb-4bbb-8bbb-222222222222")
    path = directory / f"{message_id}.json"
    payload = json_object(path.read_bytes())
    if value is None:
        del payload[field]
    else:
        payload[field] = value
    _ = path.write_text(json.dumps(payload))
    attempt = InputAttempt(RecordBinding("binding", session, 1), "original", "k-waiting")
    result = inspect_antigravity_queue(directory, message_id, attempt, max_bytes=16_384)
    assert result.delivery == "unknown"
    assert isinstance(result.output, Indeterminate)
    assert result.adoption is None
