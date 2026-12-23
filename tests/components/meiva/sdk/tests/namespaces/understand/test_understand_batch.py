# meiva:note
# meiva.understand batch (concurrent) mode: validation, order preservation, concurrency caps, and
# error propagation. The scripted text model answers each request from the request itself.

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from langchain_core.messages import BaseMessage

from meiva.understand import understand
from meiva_harness.sdk.targets import TargetFailure
from tests.components.meiva.sdk.tests.namespaces.understand.provider_support import (
    UnderstandHarness,
)
from tests.components.meiva.sdk.tests.namespaces.understand.provider_support import (
    understand_harness as understand_harness,
)


def _blocks(messages: list[BaseMessage]) -> list[dict[str, str]]:
    [message] = messages
    assert isinstance(message.content, list)
    return [block for block in message.content if isinstance(block, dict)]


def _echo_prompt(messages: list[BaseMessage]) -> str:
    return f"answer to: {_blocks(messages)[1]['text']}"


class _Peak:
    def __init__(self, hold: float) -> None:
        self._hold = hold
        self._lock = threading.Lock()
        self._inflight = 0
        self.peak = 0

    def __call__(self, messages: list[BaseMessage]) -> str:
        with self._lock:
            self._inflight += 1
            self.peak = max(self.peak, self._inflight)
        time.sleep(self._hold)
        with self._lock:
            self._inflight -= 1
        return "ok"


def test_batch_targets_validation() -> None:
    with pytest.raises(TypeError, match="takes a list of target dicts"):
        understand("not a list")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="must be a dict"):
        understand(["not a dict"])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="missing required key 'prompt'"):
        understand([{"paths": ["x.txt"]}])
    with pytest.raises(ValueError, match="exactly one of 'text' / 'paths'"):
        understand([{"prompt": "p", "paths": ["x.txt"], "text": "y"}])
    with pytest.raises(ValueError, match="exactly one of 'text' / 'paths'"):
        understand([{"prompt": "p"}])


def test_batch_text_concurrent_preserves_order(understand_harness: UnderstandHarness) -> None:
    understand_harness.text.replies = (_echo_prompt,)

    results = understand_harness.understand(
        [
            {"prompt": "first question", "text": "material A"},
            {"prompt": "second question", "text": "material B"},
            {"prompt": "third question", "text": "material C"},
        ]
    )

    assert results == [
        "answer to: first question",
        "answer to: second question",
        "answer to: third question",
    ]


def test_max_concurrent_caps_inflight_calls(understand_harness: UnderstandHarness) -> None:
    peak = _Peak(hold=0.05)
    understand_harness.text.replies = (peak,)

    results = understand_harness.understand(
        [{"prompt": f"q{i}", "text": f"m{i}"} for i in range(6)], max_concurrent=2
    )

    assert results == ["ok"] * 6
    assert peak.peak == 2


def test_a_failed_target_leaves_the_others_alone(
    understand_harness: UnderstandHarness, tmp_path: Path
) -> None:
    targets: list[dict[str, str | list[str]]] = [
        {"prompt": "q1", "text": "ok"},
        {"prompt": "q2", "paths": [str(tmp_path / "nonexistent.txt")]},
        {"prompt": "q3", "text": "also ok"},
    ]

    first, failed, last = understand_harness.understand(targets)

    assert (first, last) == ("fake answer", "fake answer")
    assert isinstance(failed, TargetFailure)
    assert "does not name an existing file" in failed.reason
