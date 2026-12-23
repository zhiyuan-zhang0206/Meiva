# Antigravity interrupt and process-tree reaping

Historical evidence from the print-mode adapter. Current cancellation uses
[ACP session/cancel](antigravity.md#interrupt-and-permission-handling).

Part of [Antigravity (agy) session bridge](antigravity.md).

`SIGINT` stops `agy` but not its tool tree: a `run_command` child can still be
running after the CLI has exited. Those pids are known only
inside this call — the model can no longer track them and the caller never saw
them — so the adapter reaps them itself, by default and without a switch.

The report still has to be honest: `settled` (the turn's foreground work is gone, as in the other adapters)
is true only when every observed pid is gone after the reap. A process that survives (permission, pid reuse, a reaper
that refuses) leaves `settled=False` and names the survivors in `remaining`;
`killed` lists what the adapter actually signalled.

Closing an active session uses the same reaping path. The session snapshots its
tree before cancelling the stream reader, whose finalizer can close and detach
the transport. This keeps a hosted cancellation or termination from losing its
observed children and claiming an unobserved close. Remaining children fail the
close; the final CLI exit status survives transport detachment.

The session itself recovers: the next turn respawns `agy` with
`--conversation <id>`.
