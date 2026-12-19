# Process Supervision

`base/sessions/posixproc.py`, `base/sessions/backend.py`,
`base/daemon/shutdown.py`, `base/daemon/health.py`: services, orchestration sessions and agent
processes are **native** sessions; agent shells are held by the machine's **pty-sessions
sidecar** ([PTY sessions — every agent interactive shell lives in the pty-sessions service](../pty/docs/pty_sessions/pty_sessions.md)).
Launchd owns the host, web and sidecar units; `host_deploy` derives and installs the
host plist, copies the release entrypoints, and reloads the installed units it discovers,
while web and sidecar plists are installed outside this repo. Daemon health
accepts either one `Liveness` heartbeat or a worst-case `LivenessGroup` whose
per-loop progress snapshots make concurrent-loop failures attributable. OS
schedulers own boot autostart; `meiva logs rotate` and `meiva logs retention`
run by hand. Launch shape, the
kill contract and the SIGTERM unwind:
[session backend](session-backend.md).

`posixproc.process_group_has_live_members(pgid)` exposes the session supervisor's
momentary numeric-group liveness observation. Zombie-only groups have no live
members. It does not establish birth identity, signal authority or closure:
group IDs can be reused, members can change during the scan, and inaccessible
members can prevent a complete observation. Native execution domains keep their
stronger retained-leader closure contract.
