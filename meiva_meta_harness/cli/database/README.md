# User command composition

`meiva_meta_harness/cli/database/runtime.py:CommandRuntime` is the one composition root of a user command:
`meiva_meta_harness.cli.main` builds it after parsing and binds it to the parsed command as `args.runtime`;
`runtime_of(args)` gives a command the runtime itself. `meiva_meta_harness.cli.main` also binds the runtime's clock
as the process clock (`base.telemetry.bind_process_clock`), so metered usage is stamped on the
same time source as everything else the command stamps.

The user command opens no cluster database: the retired data plane left no command that dials
one, so the entry binds no database factory.
