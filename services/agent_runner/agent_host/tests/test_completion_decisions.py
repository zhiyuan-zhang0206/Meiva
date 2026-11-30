import pytest

from services.agent_runner.agent_host.invocation.completion_decisions import (
    LifecycleFollowUp,
    lifecycle_follow_up,
)


@pytest.mark.parametrize(
    ("kind", "resume_turn", "wake_resumed", "exited"),
    [
        ("restart", True, True, False),
        ("restart", False, False, False),
        ("terminate", True, False, True),
        ("terminate", False, False, True),
        (None, True, False, False),
    ],
)
def test_the_committed_command_decides_the_wake_and_the_exit(
    kind: str | None, resume_turn: bool, wake_resumed: bool, exited: bool
) -> None:
    assert lifecycle_follow_up(kind, resume_turn=resume_turn) == LifecycleFollowUp(
        wake_resumed=wake_resumed, exited=exited
    )


def test_a_lifecycle_command_kind_the_host_does_not_know_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown lifecycle command kind: 'pause'"):
        lifecycle_follow_up("pause", resume_turn=False)
