# meiva:note
# Run by `test_sdk.py` in a clean interpreter whose environment names a stub host SDK socket:
# every `meiva.schedules` write an agent can make, so the test asserts the host requests they send.

from datetime import UTC, datetime
from uuid import UUID

from meiva import schedules

schedules.every(60, name="nightly", message="Check CI.")
schedules.at(
    datetime(2026, 12, 18, 9, tzinfo=UTC), name="once", message="Wake up.", target_agent_id=9
)
uuid = "0190a000-0000-7000-8000-000000000009"
for target in (uuid, UUID(uuid), "9"):
    schedules.every(60, name="named", message="Check CI.", target_agent_id=target)
schedules.every(60, name="poll", script="print(1)")
schedules.every(60, name="targeted-poll", script="print(4)", target_agent_id=9)
schedules.cron("0 3 * * *", name="nightly-poll", script="print(2)")
schedules.at(datetime(2026, 12, 18, 9, tzinfo=UTC), name="once-poll", script="print(3)")
for act in (schedules.disable, schedules.enable, schedules.run_now, schedules.cancel):
    act(7)
