# Moving a running command to the background

## Contract

`run(cmd)` without `timeout` waits `wait` seconds (default 30). A command that ends in that time
returns the plain `(stdout, stderr, returncode)` tuple. One that still runs moves to a background
shell and `run` raises `MovedToBackground` with `session_id`, `output_path`, `pid`, `stdout`,
`stderr` and `elapsed_s`. It is the same process; nothing is restarted. From then on it is an
ordinary background run: a row of the agent host's shell store, so the Inspector and the dock show
it, a log at `.shell_logs/<sid>_<label>.log` that starts with the output from before the move, one
completion message, and `sessions.kill`, `capture` and `renew`. Its lifetime is the session cap of
24 hours.

`run(cmd, timeout=N)` is a hard limit: the command tree is killed and `subprocess.TimeoutExpired`
raised. A command that cannot be moved, because the process has no agent host or the move failed,
ends the same way after `wait`, with the reason chained.

`run` raises instead of returning so that the statements after it, which were written for a
finished command, do not run
([decision](../../../docs/decisions/agents/context/2026-12-22-a-moved-command-raises.md)).

## Mechanism

The exec child's process group is killed when an execution ends, and a running process cannot be
moved to a group in another session. So every command without a hard limit leads its own process
group from the start (`ProcessKind.SHELL_COMMAND`). It stays in the exec child's session, by which
`hosting_exec_domain` recognises a command that runs inside an execution.

**The lifeline.** Leaving the group also leaves its cleanup, which the lifeline replaces: a FIFO
in the command's scratch directory. Whoever is responsible for the command holds it open for
writing. A process in the command's group blocks reading it; when the last writer closes or dies,
it sends the group TERM, waits the stop plan's grace, deletes the directory and sends KILL. One
rule covers a cancelled or killed execution, `sessions.kill`, an expired session, a terminated
agent and a dead PTY service.

**The move.** `run` starts a normal background session whose command is `follow.py`. It opens the
lifeline, copies the command's output files to its own stdout (the session's log) and exits with
the command's code. Only then does `run` close its own end. The session's log marker, completion
notice and closing are those of [`run_background`](shell.md).

**After a normal end** `run` kills the lifeline's reader and deletes the directory. When the
command left processes running in its group, it keeps the lifeline open instead, so they live until
the calling process ends and then stop.

## Differences from a run with `timeout`

- The command reads an empty stdin.
- Output that is not UTF-8 is decoded with replacement characters.
- A command killed by signal N reports `128 + N`, as a shell does.
- `run` returns when the command ends, not when the last process holding its output closes it.

A moved command, like every background run, no longer descends from the agent's process, so SDK
calls it makes itself are refused.

## Modules

- `meiva/shell/command_plan.py` (strict): the keeper script, the session label, the message.
- `meiva/shell/foreground.py`: `ForegroundCommand`: start, wait, finish, stop, move.
- `meiva/shell/follow.py`: the follower program; standard library only.

Parent: [meiva.shell — Shell Operations](shell.md).
