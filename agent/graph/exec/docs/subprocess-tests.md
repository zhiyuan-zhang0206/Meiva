# Subprocess test assumptions

`agent/graph/exec/tests/real_child/test_exec_subprocess.py` covers pure real-child
execution contracts without a live database or Redis bus. Every real child runs on a real
Execution Host the test spawns as its own child (`tests/exec_host.py`), so a deadline test
waits the real (short) unit timeout. `test_exec_host.py` proves the process topology itself:
the ancestry, the registration gate, the loss and respawn of the Execution Host, the stop on
close and the crash-loop health. After SIGKILL, a descendant can remain a zombie until its new parent
reaps it; `pid_exists()` alone cannot distinguish that state from a live process.
Cleanup assertions check live members.

`test_exec_protocol.py` checks that a failed envelope write leaves nothing at
the destination (it makes the destination a directory, a fault the disk can
produce). Commit, cleanup and durability faults of the atomic write itself, such
as a failed `replace` or `fsync`, are proved once in `base/host/atomic_io`'s own
tests; the protocol writes through `write_bytes_atomic`.

Real-child tests hand the spawn its environment and working directory as a
`ParentFacts` (`process_inputs.real_parent`), so the isolation checks (a stale
`PYTHONPATH`, a foreign cwd, ignored encoding variables) change the value, not the
test process. The editable-install guard runs in the Execution Host against the test's own
interpreter; its refusal is proved in `meiva_exec/tests/test_unit_guard.py`.
