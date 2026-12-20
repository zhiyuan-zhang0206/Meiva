from __future__ import annotations

from pathlib import Path

from meiva_meta_harness.domain.birth.harness_model_probe import probe_codex_status
from meiva_meta_harness.domain.model.harness_models import CatalogProbeResult
from meiva_meta_harness.harness.codex import TransportClosedError
from meiva_meta_harness.harness.codex.session import CodexAppServerProbe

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


def test_codex_status_probe_uses_one_attempt(tmp_path: Path) -> None:
    session = _Session(_LIVE_ACCOUNT)

    result = _status(tmp_path, session)

    assert result.error is None
    assert [model.id for model in result.models] == ["gpt-6.1-terra"]
    assert session.timeouts == [10.0]


def test_codex_status_probe_times_out_once_without_retry(tmp_path: Path) -> None:
    session = _Session(TimeoutError(), _LIVE_ACCOUNT)

    result = _status(tmp_path, session)

    assert result.models == ()
    assert result.error == "codex app-server model probe timed out after 10s"
    assert session.timeouts == [10.0]


def test_codex_status_probe_does_not_retry_a_failure_that_is_not_a_timeout(
    tmp_path: Path,
) -> None:
    session = _Session(TransportClosedError("app-server exited"), _LIVE_ACCOUNT)

    result = _status(tmp_path, session)

    assert result.models == ()
    assert result.error is not None
    assert "app-server exited" in result.error
    assert len(session.timeouts) == 1
