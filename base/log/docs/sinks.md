# Log sinks

The sinks [logging](log.md)'s `init_*` entry points assemble per
process type. `base/log/sinks.py` owns the file-sink mechanics and the stdlib
interception. Every sink writes on the machine that logged: nothing is exported.

## Sink types

- **stderr**: human-readable colored format `_HUMAN_FORMAT` (`time level a=agent_id message`), aligned with terminal scrollback habits — **not logfmt**.
- **File**: JSONL (`serialize=True` serializes the entire record as a single JSON line), rotated at 100MB / kept for 7 days (`_add_file_sink`). Without rotation `gateway.log` once grew to ~900MB.
- **Flat JSON file** (`add_flat_json_sink`): one flat JSON object per line, for a process that owns its file alone; the agent host writes `<host home>/logs/host.jsonl` with it. See [the flat JSON file](#the-flat-json-file).
- A structured event (`base.telemetry.emit`) is an ordinary record: its `extra` carries `event`, `event_category`, `event_source` and `event_attributes`, and the file sink serializes them with the rest of the record.

## The flat JSON file

`add_flat_json_sink(path, fields=..., rotation=...)` writes `flat_json_line(record, fields)` per
record, at DEBUG, owner-only (`0700` directory, `0600` file) and through `add_sink`, so redaction and
`diagnose=False` hold as for every sink. The keys, in order:

| Key | Value |
|---|---|
| `ts` | the record's instant in UTC, RFC 3339 with milliseconds and `Z` (`2026-12-18T04:18:50.642Z`) |
| `pid` | the writing process's PID |
| *fields* | the process's constant keys; the host passes `boot_id`, `home`, `release` |
| `level` | the level name (`INFO`, `WARNING`, ...) |
| `logger` | the record's logger (module) name |
| `msg` | the formatted message |
| `agent`, `inbox_id`, `trace_id` | only when the record has the `extra` binding `agent_id` (not the `-` sentinel), `inbox_id` or `trace_id` |
| `exc` | only when an exception is attached: its traceback, formatted by stdlib `traceback` (no frame variables) |

loguru treats a callable format's result as a
template, so the line is escaped for it (`<` as `\u003c`, doubled braces); a JSON reader gets the
message back unchanged.

`RotationPolicy(size_bytes, keep, max_age)` rotates the file at `size_bytes` and, at each
rotation, removes rotated files older than `max_age`, then all but the `keep` newest
(`rotated_files_to_remove` is the decision). The host's policy is 20 MB, ten files, fourteen days.
A quiet file keeps an old rotated sibling until its next rotation. One process writes the file:
its rotation is not coordinated with another writer, unlike the `agent-{N}.log` the exec
subprocesses share.

## Registration

- **No sink renders frame variables.** loguru's `diagnose` defaults to True and
  renders each traceback frame's local variables into the sink, which put a
  `RoleSecret` password and a password-bearing DSN into the journal and
  `release-executor.log`. `backtrace` (which frames show, never their values)
  stays at loguru's default.
  - `add_sink` forces `diagnose=False` and refuses `diagnose=True`.
  - `add_sink` also disables it on every handler already registered at that
    moment. loguru creates its own default stderr handler at `import loguru`, and
    a process that never calls `prepare_process_logging` — the MCP
    daemon with its own sink, the pty session server, the exec child — keeps
    it; its output went to `<home>/run/*/logs/<unit>/output.log`. Every process
    this repository starts opens a sink or runs the prelude, so this seam covers
    them all; a process that logs without opening a sink is outside the guard,
    exactly as it is outside redaction. A call at import would reach it and is
    refused: meizel's `import-time-call` rule rejects an effect that belongs to
    importing a module.
  - `diagnosing_handler_ids()` (`base/log/diagnose.py`) is the invariant read as
    a set: empty. It reads loguru's private `_exception_formatter._diagnose`
    because loguru exposes no accessor, and raises rather than report a safety it
    could not check.
  - A child process that opens its own sink and logs a failure holding a
    sentinel writes nothing but the traceback; the direct `logger.add` beside it
    is the positive control that still prints the value.
  - The `lint-logger-add-diagnose` hook
    (`scripts/lint/diagnostics/logger_add_diagnose.py`) refuses a non-test
    `logger.add` outside `base/log/` — a sink registered beside the funnel reaches
    neither the `diagnose` forcing nor the redaction patcher, and no runtime hook
    sees it after startup — and refuses one without a literal `diagnose=False`,
    `add_sink`'s own call included.
- **stderr opens first.** `init_gateway_process` opens
  it before importing `base.paths`, because that import builds Settings, and
  the build logs (a runner continuing on a stale bootstrap snapshot warns).
  Fresh executable roots call `prepare_process_logging()` before configuration
  to remove Loguru's default handler; an embedded caller keeps its own sinks.
  After that fresh prelude, a record written before any sink exists is gone.

## Stdlib interception

`_StdlibInterceptHandler` routes records from stdlib `logging.getLogger(...)` into loguru sinks (many services historically used stdlib logging), otherwise their lines would only appear on stderr and not reach the log file. Installed on the root logger; `psycopg.pool` recycling noise is gated to ERROR. `uvicorn.access`, `httpx` and `httpcore` (`HTTP_CLIENT_LOGGER_NAMES`) are gated to WARNING in every process that installs the intercept: httpx writes one INFO line per request, which was 93% of a host's stderr file before the gate.

## Logging fixture restoration

`tests/stdlib_logging.py` restores logger levels as well as handlers. Levels
live in the process-global logger manager: a later test may format a bad record
that an earlier level gate discarded. The fixture restores root and previously
named levels, and resets newly created loggers to NOTSET; it does not assume
all third-party loggers began at DEBUG.
Only changed levels go through `Logger.setLevel`, which also invalidates
descendants' effective-level caches. An unchanged logger needs no reset: each
unconditional `setLevel` would clear the caches of every logger in the process.

Process initialization tests run each role in a fresh interpreter and inspect actual
JSONL files and stderr. Repeated calls produce one record per sink
and no additional thread; cross-role calls share the process guard. Rotation
and retention tests use real files.

## Redaction before the handlers

`base/log/redaction.py` installs one process-wide loguru patcher — as the core patcher, so it runs
before every handler and every sink type above sees the same masked record. It masks a
record on its way to disk only: the caller's own objects are unchanged.

It has one rule: a value handed to the log call as a structured field (`record["extra"]`), or
nested in a mapping there, is replaced by `***` when its key is named `token`, `secret`,
`password`, `api_key`, `apikey` or `authorization` (case-insensitive). A key that merely contains
one of those words — `token_count` — keeps its value. The message text is written as it was
formatted: no pattern is matched over it, so a value interpolated into the message is not masked.

The patcher is installed by the seams that open a process's sinks (`start_process_logging` and
`init_subprocess_logger`), not by each sink. It must not reach the caller: what an agent's code
printed is evidence the agent and its logs have to agree on.

`release_process_logging` removes the sinks this process's `start_process_logging` or
`init_subprocess_logger` opened and
re-arms the initialization guard. A process that opened them keeps them until it exits; an
embedded caller that holds no release of its own (a test running a schedule round, whose
`init_gateway_process` drops it) uses this one.
