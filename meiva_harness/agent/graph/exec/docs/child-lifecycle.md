# Exec Child Lifecycle — Spawn, Timeouts and Cleanup

## Responsibility

One disposable child process per `execute_code` call: admitted by an
editable-install check, spawned from a launch plan, polled until it ends, and
always torn down the same way. What the model sees of the run (streaming, the
envelope, result dispatch) is in
[Tool Execution](exec.md); the process
boundary the graph binds is [the child process boundary](process.md).

## Spawn

- `run_in_subprocess` (`_subprocess.py`) first verifies the current interpreter's editable-install records, from the `ParentFacts` its caller read once (environment, cwd, interpreter, checkout root, allowed editable roots; built in `meiva_harness/runtime.py`). Invalid records refuse the call before any request file exists; the refusal text is `_guard.py`'s pure decision. The guard never repairs them; users must inspect and repair the installation before new work. It then spawns one disposable child per exec, from the argv, environment and cwd that `plan_child_launch` (`_child_boundary.py`) returns as values (`python -I -X utf8 -m meiva_harness.agent.execution.child`, same venv) — isolated mode keeps the inherited process cwd and `PYTHON*` environment out of trusted bootstrap import resolution, and explicit UTF-8 mode preserves portable text after `-I` ignores encoding env vars; a stuck native call is hard-killable without touching the agent process; the parent polls every 50ms; whether a beat stops on cancel or deadline is `_poll.poll_stop`'s decision. The child leads its own session and process group. Persistent `meiva.shell.sessions` live outside it, so they survive domain close

The launch plan builds the child's environment from the closed `EXEC_CHILD` recipe
in `base/host/env/processes.py` using the parent's account/host/Meiva homes and
environment: it starts from the recipe's closed OS keys, names the agent, profile
and the two envelope paths as validated launch facts, and drops `VIRTUAL_ENV`
when cwd is outside `ParentFacts.source_root` or inside a nested `.worktrees` or
`.claude/worktrees` checkout. It never copies the parent environment.

## Timeouts and cleanup

- Double-layered hard timeout: per-code `exec_timeout_seconds` (cluster default 300s, overridable per agent via `config_overlay`, positive and strictly below `exec_node_timeout_seconds`) + graph-level `exec_node_timeout_seconds` (default 1200s, defense in depth — the parent-side `asyncio.wait_for` above the whole run). The parent observes the leader's exit without reaping it. Cancel/timeout runs signal → grace → process-group kill. Every path (natural exit, cancel, timeout, error, task cancellation) then ends the same way: SIGKILL the group while the leader is unreaped, reap the leader, drain the output pipe for a bounded time, delete the request and result files; this covers `os._exit` and watchdog exits. The unreaped zombie leader pins its pgid, so cleanup never targets a recycled group number; once the leader is reaped nothing is signalled. The parent keeps the write end of the child's stdin pipe until the reap: if the parent dies first the child reads end-of-file and kills its own group ([Execution child boundaries](../../../execution/docs/child-boundaries.md))

## Entry Points

- `meiva_harness/agent/graph/exec/_subprocess.py` — `run_in_subprocess`, the spawn / poll / cleanup driver
- [`ParentFacts`](../../../execution/parent_facts.py) carries the parent process inputs. `meiva_harness/agent/graph/exec/_child_boundary.py` builds `plan_child_launch` and the pure mapping of the child's outcome onto `ExecResult` (including surfacing `exec_subprocess_aborted` with the child's `returncode` and negative POSIX signal name when a child exits without writing a result envelope, and marking a crash whose output does not name the failure); `meiva_harness/agent/graph/exec/_subprocess.py` — `read_result_envelope`, the shell that reads the envelope file
- `meiva_harness/agent/graph/exec/_guard.py`, `meiva_harness/agent/graph/exec/_poll.py` — the editable-install refusal text and the poll-beat plan

Parent: [Tool Execution](exec.md).
