# meiva.shell — Shell Operations

## What it is

Interface for executing shell commands. Three modes: one-shot `run()`, background `run_background()`, persistent sessions `sessions`.

## Core API

### One-shot
- `run(cmd, *, cwd=None, timeout=30.0) → tuple[str, str, int]` — Run a command and return `(stdout, stderr, returncode)`. An exit status of 0 indicates success. Non-zero exit does not raise. Exceeding `timeout` seconds kills the command and raises `subprocess.TimeoutExpired`. The working directory defaults to the tracked directory (`meiva.cwd`).

### Background (auto-report on completion)
- `run_background(cmd, *, name, cwd=None, timeout, notify=None) → tuple[int, str]` — Run a long command in a new persistent session, return immediately, then the session auto-closes. `name` is a lowercase slug; `cwd` defaults to the tracked directory (`meiva.cwd`), falling back to the agent workspace outside a turn. Omitted `notify` applies the target agent's `completion_notice_policy`: `all` (the default) preserves one completion message per exit and `hourly` emits a restart-safe hourly digest of every completion. Explicit `notify="always"` overrides that agent policy for this run. The message carries only the log path and the last 3 output lines; the log's last line is `[exit N]`, so the tail shows the command's own status (the message text names none). Output is streamed to `.shell_logs/<sid>_<name>.log` in workspace (relative path, can read/grep to view progress) and visible live in the session capture. `timeout` is a required hard limit in seconds (max 86400s / 24 hours) after which the session is force-killed; extend it with `sessions.renew()`. Use for one-shot long tasks like build/test/download; interactive programs still use `sessions`. Returns `(session_id, output_path)`. Pass the integer `session_id` to `sessions`.

### Persistent Sessions (`meiva.shell.sessions`)
- `new(name: str, *, cwd=None, ttl) → int` — Create a named session (name is a lowercase slug), return session ID. `cwd` defaults to the tracked directory (`meiva.cwd`), falling back to the agent workspace outside a turn. `ttl` (seconds) is **required** (max 86400 = 24 hours — sessions live at most one day): the gateway force-kills the session when it elapses, so pass a large value for a long-resident session.
- `renew(session_id, *, ttl) → datetime` — Replace an unexpired session's deadline with now plus `ttl` seconds (max 86400) and return the committed deadline. If the SDK retries after losing a database acknowledgement, it returns the original deadline and records one renewal for the call. A separate call sets its own deadline.
- `send(session_id, cmd, *, enter=True)` — Send command to session. Asynchronous—returns without waiting for command completion. `enter=False` only types without submitting.
- `send_keys(session_id, *keys)` — Send raw keystrokes (e.g., `C-c`, `Escape`, `Up`, `Enter`).
- `capture(session_id, lines=200, *, scrollback=True) → str` — Read the last N lines of output. `scrollback=False` only captures the currently visible screen (for full-screen TUI programs, `lines` is ignored).
- `kill(session_id)` — Terminate session.
- `list() → dict[int, str | None]` — List your sessions (id → name, unnamed as None).

## Key Dependencies
- [Facade and implementation](implementation.md) — the entries above read the process once and call implementations with explicit values
- [Agent Sessions](../../../agent/docs/sessions.md) — the session backend is the underlying implementation of sessions

## Notes
Background commands started by a native harness shell can be reparented when
their launcher exits. A borrowed harness handle still in their environment
cannot attach them once they leave the controller's process tree. Call
`run_background` from the attached session to start a managed shell with its
own agent context. SDK calls in it act as the shell's owner with
`owns_loop=False`. See [Harness attach](../../self/harness/docs/harness-attach.md).

Sessions retain cwd, environment variables, and background processes across commands. Sessions outside the spawning checkout, including paths under its `.worktrees/` or `.claude/worktrees/` sibling-worktree directories, receive the venv-prefixed PATH but omit `VIRTUAL_ENV`, preventing a bare uv command from selecting the spawning checkout's venv. The shell is a login shell (`bash -l -i`), so the user's profile may still reorder PATH; the home rides `MEIVA_HOME` (else `~/.meiva`), which a bare `meiva` (the host's link to the production CLI) reads. A terminal agent has all of its sessions closed deterministically, with the TTL reaper retrying any host-side cleanup failure. Other sessions survive agent, agent-host, and gateway restarts because the machine's `pty-sessions` service holds them; its own `kill`, a shell exit, TTL expiry, `meiva stop` or `meiva restart` (which close shell sessions; so do updates), a restart or crash of that service, or a machine reboot also ends them. Watchers are special sessions and appear in `sessions.list()`. TTL reclamation notifies the owner only when it interrupts a running job; an empty shell's reaping is silent.

The SDK and watchers supply
`forward_env_dict(environ, activate_venv=...)`. `PtySessionBackend.new_session` builds
the same cwd-based projection when `env` is omitted; an explicit empty dict
stays empty. The PTY shell fork clears inherited `VIRTUAL_ENV` before applying
the projection, so a launcher or permissions-helper host cannot restore an
omitted activation. Other ambient variables remain inherited; explicit
envfile activation and watcher runner overrides still win. This is a
creation-time rule; a later `cd` does not change it.

A background command's completion notice fires when the command subshell exits,
after waiting (bounded at one second) for the run's own `[exit N]` line to reach
the end of its log. The session close kills the process group the moment the
shell exits, so a `tee` caught mid-drain died with the command's last lines
still in the pipe, leaving a log file that existed and stayed empty; that line
is the proof the log is complete, and the shell does not exit before it lands.
The wait is on the file rather than on the writer: a process substitution is not
a waitable child in bash 3.2, which macOS still ships. The bound only bites when
a grandchild inherits stdout and outlives the command. The log's last line is
`[exit N]`, written before the pipe closes, so the notice's tail — and any later
read of the log — carries the command's own status; the message text still names
no status. The launch line is sourced from disk to keep long paths out of a
canonical-mode PTY input buffer, and it preserves the command status, exit
behavior and the watcher's orphan-guard parent.
