from __future__ import annotations

from base.config.domains.daemon.settings import DaemonSettings


def test_a_dotenv_that_still_sets_the_retired_reminder_keys_still_loads() -> None:
    settings = DaemonSettings.from_environment(
        {
            "MEIVA_ATTENTION_REMINDERS_ENABLED": "false",
            "MEIVA_ATTENTION_MAX_SWITCHES_5H": "3",
            "MEIVA_ATTENTION_MAX_SWITCHES_WEEK": "9",
            "MEIVA_ATTENTION_QUIET_START_HOUR": "22",
        }
    )
    assert settings.attention_quiet_start_hour == 22
    assert not hasattr(settings, "attention_reminders_enabled")
    assert not hasattr(settings, "attention_max_switches_5h")
    assert not hasattr(settings, "attention_max_switches_week")
