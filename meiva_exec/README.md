# meiva_exec — the Execution Host

The per-machine sidecar that runs every `execute_code` unit. The host spawns it as its own
child (`python -I -B -X utf8 -m meiva_exec --control-fd N`, the host's interpreter, so a unit
keeps the host's TCC identity) and supervises it. A unit's process tree is therefore
`host -> meiva_exec -> agent.execution.child`. There is no other spawn path: when the Execution
Host is down, `execute_code` fails; the host never runs a unit itself.

The target topology is [the target process topology decision](../docs/decisions/runtime/2026-12-18-target-process-topology.md).

## Connections

- **E7, control** — one socketpair the host creates; the Execution Host inherits its end. Frames:
  `harness{agent}` (carries an E8 end with SCM_RIGHTS), `harness_gone{agent}`,
  `spawned{agent,unit_id,pid}` (up), `release{unit_id}` / `refuse{unit_id}` (down), `exited` (up,
  for every unit that reported `spawned`). When E7 closes the Execution Host stops every unit
  (SIGTERM, `SHUTDOWN_GRACE_S`, SIGKILL) and exits.
- **E8, one per agent** — a socketpair the supervisor creates when the agent's first run needs
  it; one end goes to the Execution Host over E7. The agent is the connection, never a frame
  field. Frames: `run{unit_id, request_path, result_path, cwd, env, timeout_s}` and
  `cancel{unit_id}` (down), `output{unit_id,text}` and `exited{unit_id, returncode, killed_by,
  peak_footprint_mb, start_error}` (up). A closed E8 cancels that agent's units.
- **E9, a unit** — fork/exec into its own session and process group, a stdin pipe (the
  registration gate and the death watch), merged stdout/stderr, the request and result files.

Frames are newline-delimited JSON with a closed decoder (`protocol.py`): an unknown type or
field is a `FrameError` and the connection is dropped.

## Ownership

| Execution Host (`unit.py`, `service.py`) | Submitter (`agent/graph/exec/_exec_host.py`) |
|---|---|
| editable-install guard before any spawn | request and result files, their cleanup |
| spawn, the 50 ms poll, cancel > deadline > exit | the child's environment and cwd |
| SIGINT (cancel) / SIGTERM (deadline) -> grace -> SIGKILL of the group | `result_from_payload` |
| group kill while the leader is unreaped, the reap | output accumulation and streaming |
| the bounded output drain | the outer shield timeout |

`killed_by` is one of `none`, `cancel`, `timeout`, `budget`, `pressure`, `exec_lost`. `budget`
and `pressure` are reserved for the memory sampler (it belongs in the poll beat beside
`poll_stop`); `peak_footprint_mb` is always null until then. A unit's `kind` is closed
(`UnitKind`); a new kind (a schedule run) adds a member and its module in `decisions.py`.

## Registration gate

A unit blocks on one byte of stdin before any user code runs (`agent.execution.child`'s
`die_with_host`). The Execution Host reports `spawned`; the supervisor registers the pid with the
host SDK (whose ancestry check finds the host above `meiva_exec`) and answers `release`, and only
then does the Execution Host write the byte. A registration that fails answers `refuse`: the unit
is killed unrun and ends as `exec_lost`. The pipe stays open until the reap, so end-of-file still
means "parent gone" and the unit kills its own group.

## Loss and respawn

The supervisor (`supervisor.py`) owns one Execution Host per host session. When it dies, every
in-flight run ends as `exec_lost` (the submitter cannot know whether the code finished), the
supervisor drops their registrations, SIGKILLs the recorded unit groups, and respawns the
Execution Host at once; each agent reconnects E8 on its next run. Five deaths within 60 s stop
the respawns: the `exec_host` health component turns `down` and the host's `/healthz` answers
503 until the host restarts.

## Modules

- `protocol.py` (strict) — frames, `KilledBy`, `UnitKind`, encode/decode.
- `decisions.py` (strict) — the poll beat, `killed_by`, a unit's argv and environment, the crash window.
- `wire.py` — one framed socket on the event loop, with SCM_RIGHTS.
- `unit.py` — one unit's lifetime.
- `service.py` — the Execution Host's loop over E7 and the E8 connections.
- `__main__.py` — the process entry (the composition root).
- `client.py` — the submitter's end of an E8 connection.
- `supervisor.py` — the host's side: spawn, E7, registration, loss, respawn, health.
