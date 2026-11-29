from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.lm.harness.session.evidence.continuation import StdinContinuation, continuation_key
from base.lm.harness.session.evidence.model import (
    Indeterminate,
    InputAttempt,
    PersistedUndelivered,
    RecordBinding,
    VerifiedInputBinding,
)
from base.lm.harness.session.evidence.record import RecordSnapshot, read_record


@pytest.mark.parametrize(
    ("data", "budget", "reason"),
    [
        (b'{"type":"user"}\n', 8, "over_budget"),
        (b'{"type":"user"}', 64, "unsealed"),
        (b'{"type":"user"}\npartial\n', 64, "unreadable"),
        (b'{"type":"user"}\n[]\n', 64, "unreadable"),
        (b'{"type":"user"}\n\xff\n', 64, "unreadable"),
    ],
)
def test_incomplete_scan_produces_no_snapshot(
    tmp_path: Path, data: bytes, budget: int, reason: str
) -> None:
    path = tmp_path / "record.jsonl"
    _ = path.write_bytes(data)
    result = read_record(path, max_bytes=budget)
    assert isinstance(result, Indeterminate)
    assert result.reason == reason


def test_missing_file_and_directory_do_not_produce_a_snapshot(tmp_path: Path) -> None:
    for path in (None, tmp_path, tmp_path / "missing"):
        assert read_record(path, max_bytes=64) == Indeterminate("unreadable")


def test_exact_budget_includes_the_last_complete_row(tmp_path: Path) -> None:
    path = tmp_path / "record.jsonl"
    blob = b'{"x":1}\n{"x":2}\n'
    _ = path.write_bytes(blob)
    result = read_record(path, max_bytes=len(blob))
    assert isinstance(result, RecordSnapshot)
    assert [(row.offset, row.end) for row in result.rows] == [(0, 8), (8, 16)]


def _queued(key: str) -> PersistedUndelivered:
    attempt = InputAttempt(RecordBinding("old", "session", 1), "attempt-" + key, key)
    return PersistedUndelivered(attempt, VerifiedInputBinding("provider_key", key, "queue:" + key))


def test_continuation_uses_its_own_identity_across_process_generations() -> None:
    cohort = (_queued("A"), _queued("B"))
    key = continuation_key(cohort)
    assert key != continuation_key(cohort[::-1])
    assert key.startswith("reconciled-resume-")
    deadline = datetime(2026, 11, 30, tzinfo=UTC)
    resume = InputAttempt(RecordBinding("new", "session", 2), "resume-attempt", key)
    assert StdinContinuation(cohort, resume, deadline, "unknown").resume == resume
    assert StdinContinuation(cohort, resume, deadline, "checked", "seal").recheck_seal == "seal"


def test_continuation_requires_distinct_attempt_and_a_single_final_seal() -> None:
    original = _queued("A")
    cohort = (original,)
    deadline = datetime(2026, 11, 30, tzinfo=UTC)
    key = continuation_key(cohort)
    binding = original.attempt.binding
    resume = InputAttempt(binding, "resume-attempt", key)
    with pytest.raises(ValueError, match="own attempt and key"):
        _ = StdinContinuation(
            cohort, InputAttempt(binding, original.attempt.attempt_id, key), deadline
        )
    with pytest.raises(ValueError, match="own stable key"):
        _ = StdinContinuation(cohort, InputAttempt(binding, "resume-attempt", "A"), deadline)
    with pytest.raises(ValueError, match="unique original attempts"):
        _ = StdinContinuation((original, original), resume, deadline)
    with pytest.raises(ValueError, match="completed recheck"):
        _ = StdinContinuation(cohort, resume, deadline, "unknown", "speculative-seal")
    with pytest.raises(ValueError, match="completed recheck"):
        _ = StdinContinuation(cohort, resume, deadline, "checked")


def test_continuation_rejects_an_unknown_state() -> None:
    cohort = (_queued("A"),)
    resume = InputAttempt(cohort[0].attempt.binding, "resume", continuation_key(cohort))
    raw = "invalid"
    with pytest.raises(ValueError, match="continuation state"):
        _ = StdinContinuation(cohort, resume, datetime(2026, 11, 30, tzinfo=UTC), raw)  # pyright: ignore[reportArgumentType]
