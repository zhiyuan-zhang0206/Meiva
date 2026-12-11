# Live runner stack sampling

On December 11, 2026, lockwatch saw an agent-host PostgreSQL transaction spend
17–20 seconds idle between statements while retaining the agent owner row.
Database wait states identify the last SQL statement but do not identify the
next Python await. Native sampling showed the macOS event loop in kevent for
most samples. Attaching a Python sampler to the live macOS host needed
privileges unavailable to the operator.

SIGUSR2 schedules an in-process snapshot of Python threads and asyncio await
chains. The signal callback schedules the work on the loop so it cannot
interrupt a logging operation. An independent worker emits the diagnostic even
when the ordinary executor is saturated.

Review reproduced a shutdown stall when a large dump filled the ordinary log
sink. The stack content now uses a private file descriptor in the log directory.
The diagnostic worker is independent of the host's task group, so a failed
capture cannot cancel the daemon body.
