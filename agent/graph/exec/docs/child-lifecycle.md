# Exec Child Lifecycle — Spawn, Timeouts and Cleanup

## Responsibility

One disposable child process per `execute_code` call: admitted by an
editable-install check, spawned from a launch plan, polled until it ends, and
always torn down the same way. What the model sees of the run (streaming, the
envelope, result dispatch) is in
[Tool Execution](exec.md); the process
boundary the graph binds is [the child process boundary](process.md).

## Spawn

- Every child is a unit of the [Execution Host](../../../../meiva_exec/README.md), the host's own child process: the tree is `host -> meiva_exec -> agent.execution.child`. The host never spawns a child itself; when the Execution Host is down, the call fails.
- `run_on_exec_host` (`_exec_host.py`) prunes the agent's stale result files, writes the request envelope, plans the child's environment and cwd (`plan_child_launch`, `_child_boundary.py`) and submits one `run` over the agent's E8 connection (`meiva_exec.client`). It streams `output` frames into `StreamingTextIO`, forwards the cancel event as `cancel`, and maps the `exited` frame and the result envelope onto `ExecResult`.
- The Execution Host checks the interpreter's editable-install records before any spawn and refuses the unit with a `start_error` when they are invalid (`_guard.py` turns it into the refusal text). It never repairs them; operators must inspect and converge the installation before new work. It then spawns `python -I -B -X utf8 -m agent.execution.child` with its own interpreter — isolated mode keeps the inherited cwd and `PYTHON*` environment out of trusted bootstrap import resolution, and explicit UTF-8 mode preserves portable text after `-I` ignores encoding env vars. A stuck native call is hard-killable without touching the agent process (issue #184). The child leads its own session and process group. Persistent `meiva.shell.sessions` live outside it, so they survive domain close.
- The child blocks on one byte of its stdin before user code runs; the Execution Host writes it only after the host registered the child's pid for the host SDK ([the registration gate](../../../../meiva_exec/README.md#registration-gate)).

The launch plan builds the child's environment with the pure contract in
`agent/graph/exec/_child_environment.py`: it starts from `ParentFacts.environ` and names
the agent and the two envelope paths. The Execution Host drops `VIRTUAL_ENV` when the cwd is
outside the checkout its interpreter is installed from, or inside a nested `.worktrees` or
`.claude/worktrees` checkout (`meiva_exec.decisions.unit_environment`).

## Timeouts and cleanup

- Double-layered hard timeout: per-code `exec_timeout_seconds` (cluster default 300s, overridable per agent via `config_overlay`, positive and strictly below `exec_node_timeout_seconds`) is the unit's `timeout_s`, enforced by the Execution Host; graph-level `exec_node_timeout_seconds` (default 1200s) is the submitter's outer `asyncio.wait_for`. The Execution Host polls every 50 ms (`meiva_exec.decisions.poll_stop`: cancel outranks the deadline). A cancel sends SIGINT, a deadline SIGTERM, then after the grace the group is killed. Every path (natural exit, cancel, timeout, error) ends the same way: SIGKILL the group while the leader is unreaped, reap the leader, drain the output pipe for a bounded time; this covers `os._exit` and watchdog exits. The unreaped zombie leader pins its pgid, so cleanup never targets a recycled group number. The Execution Host keeps the write end of the child's stdin pipe until the reap: if it dies first the child reads end-of-file and kills its own group ([Execution child boundaries](../../../execution/docs/child-boundaries.md)). The submitter deletes the request and result files on every path; when its own task is cancelled it sends `cancel` and waits, bounded, for the unit's `exited` first.
- When the Execution Host dies, an in-flight run ends as `exec_lost` (an `ExecCrashed` naming it): whether its code finished is unknown.

## Entry Points

- `agent/graph/exec/_exec_host.py` — `run_on_exec_host`, the submitter, and `read_result_envelope`, the shell that reads the envelope file
- [`ParentFacts`](../../../execution/parent_facts.py) carries the parent process inputs. `agent/graph/exec/_child_boundary.py` builds `plan_child_launch` and the pure mapping of the child's outcome onto `ExecResult` (including surfacing `exec_subprocess_aborted` with the child's `returncode` and negative POSIX signal name when a child exits without writing a result envelope)
- `agent/graph/exec/_guard.py` — the editable-install refusal text
- [`meiva_exec`](../../../../meiva_exec/README.md) — the process side: spawn, poll, signals, reap, drain

Parent: [Tool Execution](exec.md).
