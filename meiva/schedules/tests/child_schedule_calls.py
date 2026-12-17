# meiva:note
# Run by `test_sdk.py` in a clean interpreter whose environment names a stub host SDK socket:
# every `meiva.schedules` write an agent can make, so the test asserts the host requests they send.

from datetime import UTC, datetime

from meiva import schedules

schedules.every(60, name="nightly", message="Check CI.")
schedules.at(
    datetime(2026, 12, 18, 9, tzinfo=UTC), name="once", message="Wake up.", target_agent_id=9
)
for act in (schedules.disable, schedules.enable, schedules.run_now, schedules.cancel):
    act(7)
