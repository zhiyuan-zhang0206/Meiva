# meiva:note
# Run by `test_sdk_socket.py` in a clean interpreter launched as agent 307 against a socket that
# answers through the real capability service: it creates, runs and cancels schedules through
# `meiva.schedules` and prints what came back.

import json
import sys

from meiva import schedules

made = schedules.every(60, name="check-ci", message="Check CI and report.")
ran = schedules.run_now(made.id)
poll = schedules.every(300, name="poll", script="print(1)")
assert (poll.script, poll.message, poll.target_agent_uuid) == ("print(1)", None, None)
assert schedules.get(poll.id) == poll == schedules.list()[-1]
assert schedules.cancel(poll.id).status == "cancelled"
try:
    schedules.cancel(4242)
except LookupError as exc:
    missing = str(exc)
else:
    raise AssertionError("cancelling a missing schedule succeeded")
sys.stdout.write(
    json.dumps(
        {
            "id": made.id,
            "owner": made.created_by_alias,
            "target": made.target_alias,
            "target_uuid": made.target_agent_uuid,
            "status": ran.status,
            "missing": missing,
        }
    )
)
