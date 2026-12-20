# meiva:note
# Run by `test_sdk_socket.py` in a clean interpreter launched as an agent against a socket that
# answers through the real capability service: it creates, runs and cancels schedules through
# `meiva.schedules` and prints what came back.

import json
import sys

from meiva import schedules

made = schedules.every(60, name="check-ci", message="Check CI and report.")
ran = schedules.run_now(made.id)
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
            # domain-owner-ok: reads the public meiva.schedules.Schedule field.
            "owner": made.created_by_agent_id,
            "target": made.target_agent_id,
            "status": ran.status,
            "missing": missing,
        }
    )
)
