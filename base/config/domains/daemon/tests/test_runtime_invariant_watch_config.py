from __future__ import annotations

import pytest
from pydantic import ValidationError

from base.config.domains.daemon.settings import DaemonSettings


def test_runtime_invariant_watch_defaults() -> None:
    fields = DaemonSettings.model_fields

    assert fields["runtime_invariant_watch_idle_grace_seconds"].default == 30
    assert fields["runtime_invariant_watch_confirm_rounds"].default == 2


def test_runtime_invariant_watch_reads_env_overrides() -> None:
    config = DaemonSettings.model_validate(
        {
            "MEIVA_RUNTIME_INVARIANT_WATCH_IDLE_GRACE_SECONDS": 45,
            "MEIVA_RUNTIME_INVARIANT_WATCH_CONFIRM_ROUNDS": 3,
        }
    )

    assert config.runtime_invariant_watch_idle_grace_seconds == 45
    assert config.runtime_invariant_watch_confirm_rounds == 3


def test_runtime_invariant_watch_rejects_invalid_thresholds() -> None:
    with pytest.raises(ValidationError):
        DaemonSettings.model_validate({"MEIVA_RUNTIME_INVARIANT_WATCH_IDLE_GRACE_SECONDS": -1})
    with pytest.raises(ValidationError):
        DaemonSettings.model_validate({"MEIVA_RUNTIME_INVARIANT_WATCH_CONFIRM_ROUNDS": 0})
