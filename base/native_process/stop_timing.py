"""Host cancellation diagnostics: bounded unwind and activity-clock reads.

These bounds limit diagnostic work after explicit cancellation. Graceful
maintenance waits for durable drain and fails on timeout; it does not use an
automatic SIGKILL deadline. This module is the clock-lattice family module for
the stop clocks.
"""

from __future__ import annotations

# How long a cancelled turn gets to unwind before the host reports it as
# uncancellable and stops waiting; read by the hosted turn resources, the Native
# stop claim and the hosted runtime's stall timing.
CANCEL_UNWIND_TIMEOUT_S = 5.0

# meiva:note
# A turn whose per-agent progress clock has shown no activity for this long is
# aborted by the no-progress stall guard. It covers the 1200 s exec node timeout
# plus the LLM retry budget and margin. The Meiva Harness reads it as the
# default `StallTiming.no_progress_timeout_s` unless its launch spec overrides it.
TURN_NO_PROGRESS_TIMEOUT_S = 2400.0


# meiva:note
# Legacy graceful-exit drain bound (30 s) retained beside the stop clocks; no code in
# the current tree reads it.
HOST_GRACEFUL_EXIT_DRAIN_S = 30.0

# meiva:note
# Legacy restart interrupt grace (10 s) retained beside the stop clocks; no code in the
# current tree reads it.
RESTART_INTERRUPT_GRACE_S = 10.0

# meiva:note
# Poll cadence of the interrupt watcher: how soon an in-flight model call or code run
# notices a durable cancel. The watcher polls the running turn's stop state in the
# agent's `agent.db` (`host_turns` and `host_turn_cancel_requests`, read by the
# turn's `_poll_interrupt` in `meiva_meta_harness/agent_host/invocation`) instead of
# sharing a wake listener with the claim node's idle wait; see
# `meiva_harness/agent/runtime/control/_watch.py`.
INTERRUPT_POLL_S = 2.0

# meiva:note
# Legacy host stop ceiling (50 s) retained beside the stop clocks; no code in the
# current tree reads it. The host plist rendered by `host_deploy` uses
# `unit_lifecycle`'s service shape 30 s `ExitTimeOut`.
HOST_STOP_CEILING_S = 50.0

# meiva:note
# Legacy ops drain bound (15 s) retained beside the stop clocks; no code in the current
# tree reads it.
OPS_DRAIN_S = 15.0


# meiva:note
# Legacy stop margin retained beside the stop clocks after the root supervisor was
# retired; nothing in the current tree reads it.
STOP_MARGIN_S = 5.0


# meiva:note
# The process-lifecycle stop ladder's shared bounds (table rows in
# `base/host/env/process_lifecycle.py`): default child stop grace, the short 2 s grace
# used by exec/probe/schedule-job/helper-child/ssh rows, the 3 s tool tree grace, the
# browser companion's 20 s shutdown ceiling, the schedule script's no-grace group stop,
# the launchd unit stop grace, and the request-before-signal wait for stdin-EOF/SDK closes.
STOP_DEFAULT_GRACE_S = 5.0
STOP_SHORT_GRACE_S = 2.0
STOP_PTY_SWEEP_GRACE_S = 1.0
STOP_TOOL_GRACE_S = 3.0
STOP_MCP_CLOSE_GRACE_S = 10.0
STOP_BROWSER_COMPANION_GRACE_S = 2 * STOP_MCP_CLOSE_GRACE_S
STOP_SCHEDULE_GRACE_S = 0.0
STOP_UNIT_GRACE_S = 30.0
STOP_REQUEST_GRACE_S = 5.0
NO_STOP_REQUEST_GRACE_S = 0.0
