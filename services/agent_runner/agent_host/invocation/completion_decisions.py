from dataclasses import dataclass


# meiva:note
# What the host does once the lifecycle command is committed: wake its scheduler for the note that
# continues a resumed turn (only a restart queues one), and report the turn exited when the command
# was a terminate. `kind` is None when the incarnation no longer owned the row; any other kind than
# restart or terminate is refused.
@dataclass(frozen=True)
class LifecycleFollowUp:
    wake_resumed: bool
    exited: bool


# meiva:link services/agent_runner/agent_host/lifecycle/docs/graceful-exit.md
def lifecycle_follow_up(kind: str | None, *, resume_turn: bool) -> LifecycleFollowUp:
    match kind:
        case "restart":
            return LifecycleFollowUp(wake_resumed=resume_turn, exited=False)
        case "terminate":
            return LifecycleFollowUp(wake_resumed=False, exited=True)
        case None:
            return LifecycleFollowUp(wake_resumed=False, exited=False)
        case _:
            raise ValueError(f"unknown lifecycle command kind: {kind!r}")
