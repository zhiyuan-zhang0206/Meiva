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
