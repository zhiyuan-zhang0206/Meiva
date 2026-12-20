from __future__ import annotations

from meiva_meta_harness.cli.startup.entry_plan import normalize_profile_env


def test_entry_plan_records_the_launcher_profile() -> None:
    env = {"MEIVA_PROCESS_PROFILE": "agent"}
    normalize_profile_env(env)
    assert env == {"MEIVA_LAUNCHER_PROFILE": "agent"}
