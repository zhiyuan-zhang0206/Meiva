# CLI entries

- `cli/main.py:entry()` — fresh executable logger preparation, and the one read of `sys.argv[1:]`, handed to `main(argv)` (the console script and `python -m cli` run it; `main` and `dispatch_command` take the argument list as a required parameter); `main()` — embeddable dispatch preserving caller sinks, which runs `dispatch_command(argv, producer_factory=)` with the operator event pipeline as the producer factory (a caller that needs another producer, such as a different flush interval, calls `dispatch_command` with its own factory); `cli.parsers` — `build_parser` for construction, `parse_args` for syntax, `command_options` for documentation.
- `cli/startup/` — what the entry decides as values: `entry_plan.py` (the settings-lite verbs, the launcher process profile it records, the API token a lite verb is given) and `settings_failure.py` (the wording of an unconfigured home's Settings failure).


The console script and both Python module entry paths invoke `entry()` once.
It calls `base.log.prepare_process_logging()` before dispatch loads configuration.
That operation deliberately removes sinks only for a fresh executable process.
Ordinary imports and embedded `main()` calls preserve caller logging; repeated
concrete logger initialization retains its original first-role guard.

`dispatch_command` line-buffers
stdout, hands an `agents` invocation with a node connection straight to its handler, records
and removes the launcher's process profile, reads the home once (`resolve_meiva_home()`),
opts the settings-lite verbs out of the gateway configuration fetch, parses the arguments and
calls `dispatch_parsed`. `dispatch_parsed` is where the private home directory is created (a
symlinked home is refused there) before the runtime is built. A Settings validation failure
prints the environment template; a bootstrap fetch failure prints
one line; both exit 1.

Every parsed command gets one `cli.database.runtime.CommandRuntime` with a zero-read
lazy `ConfiguredMachineIdentity`, built by `CommandRuntime.create(home)`
from the resolved home. The machine is the `node` of the host's `host.json` (`cli/database/host_node.py`:
the home is `MEIVA_NODE_HOME`, else `~/.meiva/host`); it is an agent runner on `localhost` with no
description, and a missing or unusable `node` raises `MachineNameMissing`, never a substitute name. Its `session` (`UserSession`: the user's home directory, the login
shell, whether a person is at the terminal), its `checkout` (the checkout whose code runs),
its `terminal` (the process streams), its `clock` (the UTC instant a command stamps with, over
the same `timers`) and its `rng` (the one random generator, from which `new_id()` derives a
gateway request's idempotency key) are read or built once in `create` too, so a command never
reads `Path.home()`, `$SHELL`, `repo_root()`, `sys.stdin`, the wall clock or `uuid`. The entry
binds the runtime and its telemetry producer on the namespace (`args.runtime`, `args.producer`). `CommandRuntime.helper` is the one
place the real permissions-helper factory is chosen:
`base.sessions.helperproc.helper_for(host.platform, home=home, port=...)` returns a factory of
`helper_client` for the home on macOS, which reads the helper's port (from the booted
environment's `ServiceSettings`) only when a code path calls it, and `None` on Linux. `None` means only "this platform has no helper" and is never a switch; macOS always
has one.

The init, start, stop, converge, cluster and auth entries of the legacy cluster lifecycle CLI
were retired with their modules.
