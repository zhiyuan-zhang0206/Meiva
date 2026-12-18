# Log sinks

The sinks [logging](log.md)'s `init_*` entry points assemble per
process type. `base/log/sinks.py` owns the file-sink mechanics and the stdlib
interception; the event-pipeline sink stays in `base/log/process.py`.

## Three sink types

- **stderr**: human-readable colored format `_HUMAN_FORMAT` (`time level a=agent_id message`), aligned with terminal scrollback habits — **not logfmt**.
- **File**: JSONL (`serialize=True` serializes the entire record as a single JSON line), rotated at 100MB / kept for 7 days (`_add_file_sink`). Without rotation `gateway.log` once grew to ~900MB.
- **Unified event pipeline**: `_event_sink` derives each INFO+ record to an event and enqueues it into `base/telemetry` (bounded queue + drain thread). The emitter exports each batch over OTLP (its only sink) (unified schema: `ts / trace_id / span_id / agent_id / machine / cluster / process / category / event_name / level / source / target_agent_id / attributes`), with `trace_id`/`span_id` captured from the active OTel span at enqueue time (turn_span correlation). `event` value priority: `extra["event"]` → `"log"` (`label=` is plain payload and never names an event). `payload` = extra minus dedicated columns + `msg` (original text); when `logger.opt(exception=True)` is used, automatically merges traceback / exception_type / exception_value into payload (with a guard to distinguish real exceptions from loguru's empty RecordException `NoneType: None`). `source` = `extra["source"]` (default `"system"`).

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
- **stderr opens first.** `init_gateway_process` and `init_cli_process` open
  it before importing `base.paths`, because that import builds Settings, and
  the build logs (a runner continuing on a stale bootstrap snapshot warns).
  Fresh executable roots call `prepare_process_logging()` before configuration
  to remove Loguru's default handler; an embedded caller keeps its own sinks.
  After that fresh prelude, a record written before any sink exists is gone.

## Stdlib interception

`_StdlibInterceptHandler` routes records from stdlib `logging.getLogger(...)` into loguru sinks (many services historically used stdlib logging), otherwise their lines would only appear on stderr and not enter the event stream. Installed on the root logger; `psycopg.pool` recycling noise is gated to ERROR.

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
JSONL files, stderr and event records. Repeated calls produce one record per sink
and no additional queue worker; cross-role calls share the process guard. Rotation
and retention tests use real files.

## Redaction before the handlers

`base/log/redaction.py` installs one process-wide loguru patcher — as the core patcher, so it runs
before every handler and the three sink types below all see the same masked record. It masks a
record on its way to disk only: an exec output a caller received back is unchanged.

The patcher's text rule, `redact_text` in `base/log/secret_text.py`, is pure so that every other
writer shares it instead of keeping its own: a Chat work item (`bounded_work_item`, for a host
turn's live steps and for the steps read back from a CLI's record), an external agent's reported
work step (`upsert_work_steps`) and its display (`display_to_user`), and a harness turn's error
summary (`sanitize_error_text`) are masked before they reach `agent.db`, `host.db` or the peer sync
outbox. A new path that stores tool output or agent-authored text calls `redact_text` before its
write.

A credential is recognised two ways, and nothing guesses past them.

- By name. The password in a URL's userinfo (`scheme://user:password@` becomes
  `scheme://user:***@`; the user name is the identity the URL dials as, so it stays); the value of
  a mapping key named exactly `token`, `secret`, `password`, `api_key` or `authorization`
  (case-insensitive), including when that mapping was serialized into the message; an
  `Authorization: Bearer <credential>` header; and the value of a secret-named key — a snake or
  upper-case name ending in `_TOKEN`, `_PASSWORD`, `_SECRET`, `_API_KEY`, `_PRIVATE_KEY` or
  `_ACCESS_KEY`, a camel-case one such as `accessToken` or `SecretAccessKey`, or `PASSWORD`,
  `api_key`, `x-api-key`, `secret_key` — in every form a tool prints one: `KEY=value`, `export KEY=value`,
  `KEY: value`, `"KEY": "value"`, `launchctl print`'s `"KEY" => "value"` and `KEY => value`, and a
  plist's `<key>KEY</key><string>value</string>`. The key and its quoting stay
  (`MEIVA_API_TOKEN=***`).
- By shape, whatever the key or with none: Anthropic `sk-ant-oat01-…`/`sk-ant-api03-…`, OpenAI
  `sk-proj-…`/`sk-svcacct-…`, any other `sk-` key with a body of 16 or more characters (DeepSeek,
  OpenRouter), GitHub `ghp_`/`gho_`/`ghs_`/`github_pat_`, Slack `xoxb-`-style tokens, Google
  `AIza…`, a long JWT, and an AWS secret key printed next to its `AKIA`/`ASIA` access key id. The
  mask keeps the provider prefix and no body character (`sk-ant-oat01-***`), so a reader still
  knows what was there.

A key that merely contains one of those words — `token_count`, `PASSWORD_POLICY`,
`TOKENIZER_PATH` — keeps its value, and so does a value with no provider prefix: a git SHA, a
sha256 digest, a UUID or an access key id alone. The line that diagnoses a failure is usually the
one next to the credential.

The patcher is installed by the seams that open a process's sinks (`start_process_logging` and
`init_subprocess_logger`), not by each sink. It must not reach the caller: what an agent's code
printed is evidence the agent and its logs have to agree on.

The rule cannot live in `base.host.net.url_text`'s `redacted_url`: the root manifest declares
`"log" = ["paths"]`, and `base.host` declares `base.log`, so importing it would close a cycle.

Embedded CLI commands own the sinks installed during their logging initialization.
Command shutdown removes those sinks before the caller closes captured stderr;
subsequent invocations can initialize again. An already initialized daemon retains
ownership of its sinks when it invokes a CLI command.

`release_process_logging` removes the sinks this process's `start_process_logging` or
`init_subprocess_logger` opened and
re-arms the initialization guard. A process that opened them keeps them until it exits; an
embedded caller that holds no release of its own (a test running a schedule round, whose
`init_gateway_process` drops it) uses this one. The event sink `add_event_sink` registers is released
apart, by `release_event_sink` in `base.telemetry.process_logging`.
