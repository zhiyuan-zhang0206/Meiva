# Root control contract

`base/native_process/root_control/` holds what both ends of the root supervisor's local
control plane speak, so lower layers reach the root without importing the
service ([Meiva Root — one application service owner](../../../../services/supervision/meiva_root/docs/meiva_root.md) is the server).

- `ipc.py` — one JSON object per line, capped at 64 KiB; requests and responses
  are validated fail-fast, unknown verbs and error codes are rejected. It owns
  `UnitState` (`running` / `stopped`); successful status replies require a unit
  roster with a valid id and known state on every row.
- `client.py` — `RootClient`, one blocking connection per call. A `status`
  reply must name the kernel-reported Unix-socket peer; `root_process` reads
  the captured native birth and never adopts a current PID occupant. A stop with
  an admitted root checks that birth against the connected peer before it sends
  each unit stop. Reusing the socket path therefore gives a replacement process
  no authority to receive the old operation's requests. A missing
  or unknown unit state rejects the reply; consumers that read a unit roster
  classify an absent unit, a stopped state, or a positively dead/reused native
  birth as not running.

Consumers below the service: the start-serving gate (`base/deploy/lifecycle/start_serving.py`)
authenticates the live root generation through `RootClient.status()`.
Import-linter's "base must not import services" contract keeps this direction.
