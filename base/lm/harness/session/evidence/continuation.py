from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, get_args

from base.lm.harness.session.evidence.model import InputAttempt, PersistedUndelivered

# meiva:link base/lm/harness/docs/input-output-evidence.md


def continuation_key(originals: tuple[PersistedUndelivered, ...]) -> str:
    return continuation_key_from_attempts(item.attempt.attempt_id for item in originals)


def continuation_key_from_attempts(attempt_ids: Iterable[str]) -> str:
    digest = hashlib.sha256()
    for attempt_id in attempt_ids:
        raw = attempt_id.encode()
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
    return f"reconciled-resume-{digest.hexdigest()}"


ContinuationState = Literal["planned", "dispatching", "receipt", "unknown", "checked"]


@dataclass(frozen=True, slots=True)
class StdinContinuation:
    originals: tuple[PersistedUndelivered, ...]
    resume: InputAttempt
    deadline: datetime
    state: ContinuationState = "planned"
    recheck_seal: str | None = None

    def __post_init__(self) -> None:
        original_attempts = tuple(item.attempt for item in self.originals)
        if not original_attempts:
            raise ValueError("A continuation requires a frozen cohort")
        if self.deadline.utcoffset() is None:
            raise ValueError("A continuation requires a durable deadline")
        if len({item.attempt_id for item in original_attempts}) != len(original_attempts):
            raise ValueError("A continuation requires unique original attempts")
        if len({item.input_key for item in original_attempts}) != len(original_attempts):
            raise ValueError("A continuation requires unique original keys")
        if not self.resume.attempt_id or self.resume.input_key != continuation_key(self.originals):
            raise ValueError("A continuation requires its own stable key and attempt")
        for item in self.originals:
            self._validate_original(item)
        if self.state not in get_args(ContinuationState):
            raise ValueError("Unknown continuation state")
        if (self.state == "checked") != bool(self.recheck_seal):
            raise ValueError("Only a completed recheck carries a seal")

    def _validate_original(self, item: PersistedUndelivered) -> None:
        attempt = item.attempt
        if (
            item.queue_receipt.basis != "provider_key"
            or item.queue_receipt.key != attempt.input_key
        ):
            raise ValueError("The original attempt requires an exact queue receipt")
        if self.resume.binding.session != attempt.binding.session:
            raise ValueError("A continuation must use the original session's queue")
        if (
            self.resume.attempt_id == attempt.attempt_id
            or self.resume.input_key == attempt.input_key
        ):
            raise ValueError("A continuation must use its own attempt and key")
