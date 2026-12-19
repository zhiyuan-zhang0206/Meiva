# Native helper test evidence

`test_helper_retirement.py` uses the live interpreter for its replacement guard;
a copied binary can fail launch constraints with a native GUI error. Its
shutdown harness compiles the real daemon and keeps socket, dispatch and wait
behavior while replacing desktop effects and removing TCC/preflight. A fresh
test binary has no Screen Recording grant. These checks do not establish live
Screen Recording permission, signing or launchd registration. Short Unix-socket
paths are deliberate.

`tests/components/services/test_helper_child_custody_contract.py` also compiles
the real daemon and restarts it on the same socket: it spawns one child, kills
the helper, starts a replacement, and checks that `spawn` reuses the adopted
child by PID + start time while `session_has`, `session_list` and `signal`
agree. A table entry naming a live PID with a different start time is refused
as a recycled PID and never adopted or signalled.
