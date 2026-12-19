from __future__ import annotations

from pathlib import Path

import pytest

from base.agents.birth.harness_model_probe import (
    ProbeTimeouts,
    probe_codex_status,
    retry_once_on_timeout,
)
from base.agents.model.harness_models import CatalogProbeResult
from base.lm.harness.codex import TransportClosedError
from base.lm.harness.codex.session import CodexAppServerProbe

_LIVE_ACCOUNT = CodexAppServerProbe(
    models_page={
        "data": [
            {
                "id": "gpt-6.1-terra",
                "isDefault": True,
                "defaultReasoningEffort": "low",
                "supportedReasoningEfforts": [{"reasoningEffort": "low"}],
            }
        ]
    },
    account_result={"account": {"type": "chatgpt"}, "requiresOpenaiAuth": False},
    account_error=None,
    account_error_code=None,
    stderr_text="",
)


class _Session:
    def __init__(self, *outcomes: CodexAppServerProbe | BaseException) -> None:
        self.outcomes = list(outcomes)
        self.timeouts: list[float] = []

    async def __call__(self, binary: str, **kwargs: object) -> CodexAppServerProbe:
        timeout = kwargs["timeout"]
        assert isinstance(timeout, float)
        self.timeouts.append(timeout)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _status(tmp_path: Path, session: _Session) -> CatalogProbeResult:
    return probe_codex_status("codex", user_home=tmp_path, environment={}, session=session)


def test_codex_status_probe_retries_once_when_the_first_attempt_times_out(tmp_path: Path) -> None:
    session = _Session(TimeoutError(), _LIVE_ACCOUNT)

    result = _status(tmp_path, session)

    assert result.error is None
    assert [model.id for model in result.models] == ["gpt-6.1-terra"]
    assert session.timeouts == [10.0, 10.0]


def test_codex_status_probe_gives_up_after_one_retry(tmp_path: Path) -> None:
    session = _Session(TimeoutError(), TimeoutError(), _LIVE_ACCOUNT)

    result = _status(tmp_path, session)

    assert result.models == ()
    assert result.error is not None
    assert "timed out after 10s and again after 10s" in result.error
    assert len(session.timeouts) == 2


def test_codex_status_probe_does_not_retry_a_failure_that_is_not_a_timeout(
    tmp_path: Path,
) -> None:
    session = _Session(TransportClosedError("app-server exited"), _LIVE_ACCOUNT)

    result = _status(tmp_path, session)

    assert result.models == ()
    assert result.error is not None
    assert "app-server exited" in result.error
    assert len(session.timeouts) == 1


def test_a_budget_without_a_retry_bound_fails_on_the_first_timeout() -> None:
    seen: list[float] = []

    def attempt(timeout: float) -> str:
        seen.append(timeout)
        raise TimeoutError

    with pytest.raises(TimeoutError):
        retry_once_on_timeout(ProbeTimeouts(first=8.0), attempt)

    assert seen == [8.0]
