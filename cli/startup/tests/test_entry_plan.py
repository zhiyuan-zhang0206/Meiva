from __future__ import annotations

from cli.startup.entry_plan import (
    LITE_VERBS,
    normalize_profile_env,
    select_lite_api_token,
    uses_lite_config,
)


def test_lite_verbs_skip_the_config_fetch() -> None:
    assert "agents" in LITE_VERBS and "schedules" in LITE_VERBS
    assert uses_lite_config(["agents", "ls"])
    assert uses_lite_config(["logs", "maintenance"])
    assert not uses_lite_config([])
    assert not uses_lite_config(["jobs", "heartbeats"])


def test_harness_status_runs_with_lite_config() -> None:
    assert uses_lite_config(["harness", "status"])
    assert not uses_lite_config(["harness", "exec"])


def test_entry_plan_profile_and_token_selection() -> None:
    env = {"MEIVA_PROCESS_PROFILE": "agent"}
    normalize_profile_env(env)
    assert env == {"MEIVA_LAUNCHER_PROFILE": "agent"}
    assert (
        select_lite_api_token(
            explicit_bearer=None,
            has_launcher_context=False,
            local_config_source=False,
            capability_bearer="cap-bearer",
        )
        == "cap-bearer"
    )
    assert (
        select_lite_api_token(
            explicit_bearer="explicit",
            has_launcher_context=False,
            local_config_source=False,
            capability_bearer="cap-bearer",
        )
        is None
    )
