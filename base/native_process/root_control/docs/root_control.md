# Root control contract

`base/native_process/root_control/` holds the local control-plane wire protocol
and Unix-socket client left from the retired root supervisor. No root supervisor
runs in this tree; the package remains for the host instance lock, native peer
identity, and the permissions helper's launchd checks.

- `ipc.py` — one JSON object per line, capped at 64 KiB; requests and responses
  are validated fail-fast, unknown verbs and error codes are rejected. It owns
  `UnitState` (`running` / `stopped`); successful status replies require a unit
  roster with a valid id and known state on every row.
- `client.py` — `RootClient`, one blocking connection per call. A `status`
  reply must name the kernel-reported Unix-socket peer; `root_process` reads
  the captured native birth and never adopts a current PID occupant. A stop with
  an admitted root checks that birth against the connected peer before it sends
  each unit stop. A missing or unknown unit state rejects the reply; consumers
  that read a unit roster
  classify an absent unit, a stopped state, or a positively dead/reused native
  birth as not running.
- `instance_lock.py` — the per-home `flock` instance lock used by the host and
  permissions-helper lifecycle.
- `unit_receipt.py` — decodes and validates a persisted native birth.

Import-linter's "base must not import services" contract keeps this package below
the service layer.
