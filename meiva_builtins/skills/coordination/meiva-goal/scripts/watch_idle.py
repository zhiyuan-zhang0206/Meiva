# meiva:note
# Reference watcher body for the meiva-goal skill.
#
# After substituting TARGET_AGENT_ID, write this code to a script file and launch
# it with `meiva.shell.run_background(command, timeout=21600, name="goal-idle")`. It waits until the agent you are watching finishes
# a turn and goes idle, then delivers one wake message (`meiva.agents.send_message`) so you wake
# up and judge that agent's progress against the goal.
#
# The wake is sent once; the SDK's own bounded retries are the only retry. If
# the send still fails the watcher logs the error and exits 2, so the launcher
# gets an exit notice and re-launches; a wake that lands in a host / agent
# restart window is not redelivered.
#
# Runtime notes:
# - This program runs under the same Python environment, configuration, and
#   machine credentials as the agent that launched it.
# - `meiva.agents.send_message(meiva.self.AGENT_ID, content)` delivers `content` back to you (the launching agent)
#   as a new incoming message.
# - The watcher only polls the target's status through the SDK
#   (`meiva.agents.get_status`), so an already-idle target wakes the launcher on the
#   first read and no event-stream connection is needed.

import time
import uuid

import meiva

# meiva:note
# Substitute before launching: the id of the agent you want to watch.
TARGET_AGENT_ID = ""

# meiva:note
# An agent's status changes every time it starts or ends a turn. "idling"
# means it ended its turn and is waiting for the next message -- the moment to
# check whether the goal is met.
IDLE_STATUS = "idling"
RUNNING_STATUS = "running"
UNAVAILABLE_STATUS = "unavailable"

# meiva:note
# The host refuses a message without an operation key; one key per launch keeps the single
# wake idempotent across the SDK's own retries.
WAKE_OPERATION_KEY = f"goal-idle-wake-{uuid.uuid4()}"


def _notify(target_id: str) -> None:
    message = (
        f"target agent {target_id} idled -- inspect its recent output and judge it against the goal"
    )
    try:
        meiva.agents.send_message(meiva.self.AGENT_ID, message, operation_key=WAKE_OPERATION_KEY)
    except Exception as exc:
        print(f"wake delivery failed: {exc!r}", flush=True)
        raise SystemExit(2) from None


# meiva:note
# Poll the target's status until it idles, then remind once.
#
# A failed observation (an error or an "unavailable" status) prints once and retries on the next
# poll; the 6h background shell TTL remains the outer safety bound, so a persistently failing read
# also wakes the launching agent eventually (via the watcher's own exit). The watch exits after one
# reminder; a later idle transition needs a fresh launch.
def watch(target_id: str, interval_s: float = 5.0) -> None:
    failing = False
    while True:
        try:
            status = meiva.agents.get_status(target_id).status
        except Exception as exc:
            if not failing:
                failing = True
                print(f"status read failed, retrying every {interval_s}s: {exc!r}", flush=True)
            time.sleep(interval_s)
            continue
        if status == UNAVAILABLE_STATUS:
            if not failing:
                failing = True
                print(
                    f"status read failed, retrying every {interval_s}s: status unavailable",
                    flush=True,
                )
            time.sleep(interval_s)
            continue
        if failing:
            failing = False
            print("status read recovered", flush=True)
        if status == IDLE_STATUS:
            _notify(target_id)
            return
        if status != RUNNING_STATUS:
            raise ValueError(f"Unknown agent status: {status!r}")
        time.sleep(interval_s)


if __name__ == "__main__":
    watch(TARGET_AGENT_ID)
