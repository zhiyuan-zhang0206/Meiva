import json

import pytest

from base.agents.messages.external_caller import external_caller


def test_absence_stays_absent_not_human() -> None:
    assert external_caller(env={}) is None


def test_explicit_profile_is_read_as_the_external_agent() -> None:
    caller = external_caller(
        env={
            "MEIVA_CALLER_IDENTITY": json.dumps(
                {"kind": "external_agent", "subject": "codex", "instance": "run-42"}
            ),
            "MEIVA_AGENT_ID": "305",
        }
    )
    assert caller is not None
    assert caller.source() == "external_agent:codex:run-42"


@pytest.mark.parametrize(
    "profile",
    [
        "{}",
        "null",
        "bad",
        '{"kind":"human","subject":"user"}',
        '{"kind":"unknown","subject":"cli"}',
        '{"kind":"external_agent","subject":"codex","scopes":["kill"]}',
    ],
)
def test_invalid_profile_fails_without_fallback(profile: str) -> None:
    with pytest.raises(ValueError):
        external_caller(env={"MEIVA_CALLER_IDENTITY": profile})
