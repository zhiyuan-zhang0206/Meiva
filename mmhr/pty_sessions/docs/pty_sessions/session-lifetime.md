# PTY session lifetime

- **create** — `new` serializes admission inside the service's allocation lock
  until the session is registered. An existing live same-name session is
  accepted as is (idempotent). The pty fork happens in a
  request thread of a multi-threaded process, so the child does only what
  cannot wait on a lock another thread held (a window-size ioctl, chdir,
  signal-disposition resets, exec with an environment built beforehand), and
  the master is made non-inheritable at once.
- **death** — the loop reads the master until the shell exits (EOF, or the
  exit check every 0.5 s when a background child keeps the slave open), removes the
  session from the table first (a concurrent same-name `new` can never adopt a
  dying session), then reaps the child and closes the master.
- **kill** — closes the known shell session with bounded known-group
  signaling ([session kill](../session-kill.md)).
- **signals** — a stray signal at the shell's tree cannot take the service
  down; the service handles SIGTERM and SIGINT by closing what is alive and
  exiting.

## Dependencies

- [PTY sessions](pty_sessions.md) — the service and its client.
- [session kill](../session-kill.md) — what a `kill` takes.
