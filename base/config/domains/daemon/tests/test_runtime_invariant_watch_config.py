from __future__ import annotations

import pytest
from pydantic import ValidationError

from base.config.domains.daemon.settings import DaemonSettings


def test_runtime_invariant_watch_defaults() -> None:
    fields = DaemonSettings.model_fields

    assert fields["runtime_invariant_watch_idle_grace_seconds"].default == 30
    assert fields["runtime_invariant_watch_confirm_rounds"].default == 2
    assert fields["runtime_invariant_watch_max_alerts_per_message"].default == 20
    assert fields["runtime_invariant_watch_acked_check_window"].default == 20
    assert fields["runtime_invariant_watch_max_delivery_attempts"].default == 5
    assert fields["runtime_invariant_watch_send_timeout_seconds"].default == 20.0
    assert fields["runtime_invariant_watch_lead_agent_id"].default == 405
    assert fields["runtime_invariant_watch_ops_agent_id"].default == 1818


def test_runtime_invariant_watch_reads_env_overrides() -> None:
    config = DaemonSettings.model_validate(
        {
            "MEIVA_RUNTIME_INVARIANT_WATCH_IDLE_GRACE_SECONDS": 45,
            "MEIVA_RUNTIME_INVARIANT_WATCH_CONFIRM_ROUNDS": 3,
            "MEIVA_RUNTIME_INVARIANT_WATCH_MAX_ALERTS_PER_MESSAGE": 10,
            "MEIVA_RUNTIME_INVARIANT_WATCH_ACKED_CHECK_WINDOW": 5,
            "MEIVA_RUNTIME_INVARIANT_WATCH_MAX_DELIVERY_ATTEMPTS": 3,
            "MEIVA_RUNTIME_INVARIANT_WATCH_SEND_TIMEOUT_SECONDS": 15.0,
            "MEIVA_RUNTIME_INVARIANT_LEAD_AGENT": 900,
            "MEIVA_RUNTIME_INVARIANT_OPS_AGENT": 901,
        }
    )

    assert config.runtime_invariant_watch_idle_grace_seconds == 45
    assert config.runtime_invariant_watch_confirm_rounds == 3
    assert config.runtime_invariant_watch_max_alerts_per_message == 10
    assert config.runtime_invariant_watch_acked_check_window == 5
    assert config.runtime_invariant_watch_max_delivery_attempts == 3
    assert config.runtime_invariant_watch_send_timeout_seconds == 15.0
    assert config.runtime_invariant_watch_lead_agent_id == 900
    assert config.runtime_invariant_watch_ops_agent_id == 901


@pytest.mark.parametrize(
    ("alias", "bad_value"),
    [
        ("MEIVA_RUNTIME_INVARIANT_WATCH_IDLE_GRACE_SECONDS", -1),
        ("MEIVA_RUNTIME_INVARIANT_WATCH_CONFIRM_ROUNDS", 0),
        ("MEIVA_RUNTIME_INVARIANT_WATCH_MAX_ALERTS_PER_MESSAGE", 0),
        ("MEIVA_RUNTIME_INVARIANT_WATCH_ACKED_CHECK_WINDOW", -1),
        ("MEIVA_RUNTIME_INVARIANT_WATCH_MAX_DELIVERY_ATTEMPTS", 0),
        ("MEIVA_RUNTIME_INVARIANT_WATCH_SEND_TIMEOUT_SECONDS", 0.0),
        ("MEIVA_RUNTIME_INVARIANT_WATCH_SEND_TIMEOUT_SECONDS", 61.0),
        ("MEIVA_RUNTIME_INVARIANT_LEAD_AGENT", 0),
        ("MEIVA_RUNTIME_INVARIANT_OPS_AGENT", 0),
    ],
)
def test_runtime_invariant_watch_rejects_invalid_thresholds(
    alias: str, bad_value: int | float
) -> None:
    with pytest.raises(ValidationError):
        DaemonSettings.model_validate({alias: bad_value})
