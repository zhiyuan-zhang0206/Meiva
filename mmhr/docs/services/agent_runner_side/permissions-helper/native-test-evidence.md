# Native helper test evidence

`test_helper_retirement.py` uses the live interpreter for its replacement guard;
a copied binary can fail launch constraints with a native GUI error. Short Unix-socket
paths are deliberate.

`tests/components/services/test_helper_child_custody_contract.py` also compiles
the real daemon and restarts it on the same socket: it spawns one child, kills
the helper, starts a replacement, and checks that `spawn` reuses the adopted
child by PID + start time while `session_has`, `session_list` and `signal`
agree. A table entry naming a live PID with a different start time is refused
as a recycled PID and never adopted or signalled. The same real-daemon fixture
covers corrupt JSON and an invalid entry (renamed to `.corrupt`, helper still
serving), a child exiting while the helper is down, and the Swift-reported
`create_time` matching the
Python process-table reading.

`tests/native/` runs slices of the real Swift source over inert system calls, so no test posts an
event, reads another app or captures the screen. Three files also use real, private system objects:
`test_native_wire.py` a Unix socket in the test's directory (clients that leave early, signals during
reads and writes, a reply that is not JSON, an endless request line) and a log nobody reads,
`test_native_sessions.py` children of its own and a log that cannot be written, and
`test_native_observations.py` a script in place of the system capture tool, one that ignores SIGTERM too.
That a tool is never signalled once it was reaped is shown with a scripted child, because no real one can
be made to end between two system calls. How
many UTF-16 units one posted key event delivers cannot be observed without posting it, so the typing
test checks the size of each payload and not what macOS would drop.
