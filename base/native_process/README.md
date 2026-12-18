# Native process primitives

`base/native_process/` owns native process identity, observation, signaling and root control.
Its component nodes describe the current contracts and implementation.

`runtime_incarnation.RuntimeIncarnation` is the immutable original admission.
The host retains it after admission commits and hands the same object to
`MeivaContext.original_incarnation`; context copies preserve that reference.
The disposable child receives it in its request envelope and binds it through
the existing SDK process-context entry. A successor read cannot replace it.

`turn_identity.HostedTurnResources` holds the unresolved domains and late-reader
completions of one actual hosted turn Task. The host creates the scope before
starting the Task and passes it through `MeivaContext.hosted_resources` to exec
and settlement. Exact request/domain identity is required to discharge an entry.
`HostedServiceResources` is the explicit host lifespan that owns the real turn
roots, interrupt watchers and late completion tasks across turns. A late unknown
is reported immediately with its original scope, retained, and raised at service
stop/join without cancelling another agent. The existing cancellation-diagnostic
budget bounds join by an absolute deadline. Unfinished tasks keep their actual
handles, clients and pools until the daemon's existing hard exit; expiry is not
resource settlement. Successful join precedes client and database pool closure.
Hosted work, invocation and settlement register their original child Tasks in
this same service span. Registration keeps each result and exception intact;
it neither wraps the Task nor makes a failed invocation quiescent. Foreground
callers that classify their own child outcome register with `hold_task` (keeping
the child in `_pending` across the join deadline and recording only unsettled
exceptions or uncancellable stragglers), while `retain_task(..., settled=...)`
excludes bounded caller-settled aborts from `failures` and retains every
unknown or late failure for service stop/join. A retained turn may register its
necessary settlement after service stop starts, and the same remaining join
deadline still applies.
Direct graph embedders with a database interrupt pool must create this service,
obtain a turn scope, pass it as `MeivaContext.hosted_resources`, and join the service
before closing their clients. `pool=None` subscriptions need no watcher owner.
Neither primitive exposes an ambient current getter or uses a ContextVar.
Graph identity comes from `Runtime[MeivaContext]` and SDK identity from the
execution process entry. Native ownership and resource-settlement fences remain
distinct from ordinary log attribution.

## Native birth identity

`ownership.process_birth_key` compares explicit PID, timestamp, kernel ticks and platform facts.
Linux requires positive integer start ticks and never substitutes a wall timestamp; other
platforms retain their existing timestamp fallback when ticks are absent.
`kernel_identity` reads `/proc/<pid>/stat`, the Linux boot UUID and the Darwin boot-session UUID.
These observations remain fresh per call; missing or malformed evidence is not cached or
reinterpreted as process exit. `ownership` retains capture, double-read, liveness and signal
authority decisions. The package initializer has no implementation or compatibility re-exports,
so importing another native-process primitive does not import this kernel-reading owner.

## Platform facts

`os_platform.is_linux()` and `os_platform.is_macos()`
read Python's `sys.platform` directly without retaining process-level copies.
Platform-dependent socket directory and length choices are made when the socket
is requested, rather than cached when its owner module imports.
Disk sampling uses the macOS data volume on macOS and `/` on other POSIX hosts;
no `uname` probe runs when the module imports.
Loaded commit and code version are separate boot facts and retain their frozen
process-generation contract.

## Signalling through a port

`process_control.ProcessControl` is the port for `kill`, `killpg`, `getpgid` and `getsid`,
the calls whose failure a test must be able to cause. A component that signals takes it as a
required argument; a composition root passes `SYSTEM_PROCESS_CONTROL`.
`ExecProcessDomain.launch_posix` takes the port with the launch and keeps that same one for
every later group signal. It starts the child in a new session, and `signal` and `kill_and_reap`
reach the group only while the leader is unreaped: the leader's zombie keeps the group number
reserved, so a reaped leader means the number may belong to someone else and nothing is sent.
`tests/fake_process_control.FakeProcessControl` records the signals in
order and sends none, refuses chosen targets, answers group and session reads from a table, and can
forward to the system implementation for a test that signals a real child. Observing who is in a
group stays with `ownership`.

## File-creation masks

`umask/masks.py` names the two masks of a host. A launchd unit runs under `UNIT_UMASK` (`0o077`, written to
the plist as launchd's integer `Umask` key, 63), so the databases, logs and sockets a unit creates are
owner-only. Agent and terminal work runs under `AGENT_CHILD_UMASK` (`0o022`), so a file it creates
keeps the mode it had before the units were narrowed. Every spawn site that starts such work resets
the mask in the child only, never in the spawning process:

| Spawn site | How the child gets `AGENT_CHILD_UMASK` |
|---|---|
| `ExecProcessDomain.launch_posix` (every `execute_code` child) | `umask=` on `Popen`; the launch refuses a caller's own `umask` |
| harness app-server and ACP transports (`codex`, `antigravity`) | `umask=` on the asyncio launch |
| the Claude Code CLI, started by the SDK, whose launch takes no mask (`base/lm/harness/claude/options.py`) | `launcher_for` swaps in `umask/agent_umask_exec.sh`, which sets the mask and execs the CLI named by `MEIVA_AGENT_UMASK_TARGET`, removing the variable first |
| host schedule script runs | `umask=` on `Popen` |
| `base.native_process.reparent` (shell sessions) | `reset_agent_umask()` after the log files are opened, so the logs stay owner-only |
| `pty_sessions.session.fork_shell` (terminal shells) | `reset_agent_umask()` in the forked child before the exec |

Sidecar-internal helpers keep the unit's mask: the Chrome and SSH tunnel launches, the deployer's own
subprocesses, harness login and model probes, and the subscription balance probes. The permissions
helper's spawns are launched by that helper under its own job.

## Documented components

- [Root control contract — protocol and Unix-socket client](root_control/docs/root_control.md) — Root control contract — protocol and Unix-socket client.

## Captured code as an entry-owned value

`loaded_commit.LoadedCommit.capture()` returns the source image captured at an
explicit process entry. Its `sha` is also the health response's fact: reading it
never invokes Git. `code_version.CodeVersion` retains that image and lazily
counts its first-parent commits, even if the checkout moves before the first
version read. An unknown capture stays unknown and raises `CodeVersionError`
when a gated database needs a version; a later checkout cannot stand in for the
image the process loaded.

A release tree has no `.git`. Its root carries `.meiva-release.json`
(`loaded_commit.RELEASE_RECORD`: commit, first-parent count, UTC commit time),
and `capture()` reads that record instead of running Git, keeping the count on
the image so `CodeVersion` never counts. A record that does not parse is an
unknown capture.

## Clock-epoch test construction

`tests/test_proc_tree.py::test_capture_and_verify_span_clock_epochs` leaves one
epoch unpatched. The locked psutil macOS correction adds absolute boot-time
drift for either sign, so symmetric positive/negative patches would model the
same correction magnitude rather than two distinct epochs.
