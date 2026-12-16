# Operator command composition

`cli/database/__init__.py:operator_event_pipeline(machine, home, now, otlp_enabled=,
otlp_endpoint=, rng=)` returns one command-owned lazy `OperatorEventPipeline`. `cli.main` builds it
after parsing and binds it to the parsed command as `args.producer`; `producer_of(args)` gives a
command the callable it takes, and `pipeline_owner_of(args)` the owner itself, for the paths that
also initialize logging and close the command through it.

The owner retains one lazy pipeline for logging and health initialization and cold command
reporters; `OperatorEventPipeline(..., flush_interval_s=)` sets how long its writer holds a partial
batch (0.5 seconds by default). Producer ports are `Callable[[], EventPipeline]`; the owner retains
`EventPipeline | None` and returns the original `EventPipeline`. `close` returns its `DrainResult`,
or `None` for a quiet owner; `main` closes only a constructed writer within a finite budget, without
opening a writer for quiet or help paths. Unfinished writers remain owned and are reported; an
original worker error propagates, or becomes a note on the command's primary exception. Existing
emitter bindings still close their downstream process sinks at normal exit.

The operator command opens no cluster database: the retired data plane left no command that dials
one, so the entry binds no database factory.

CLI business tests borrow a writer through the explicit, non-autouse
`tests/path_scoped/cli_tests.py:operator_pipeline` fixture. Tests outside the existing fixture
scopes import this fixture explicitly; they do not extend scope declarations or inherit unrelated
autouse inputs.
