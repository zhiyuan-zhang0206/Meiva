# Logging

`base.log` supplies the lightweight shared logger without importing telemetry or changing sinks. Fresh roots call
`prepare_process_logging()` before configuration. The CLI console script and
both `python -m` paths use `cli.main.entry`; embedded `main()` retains caller
logging. The exec-child executable branch prepares before SDK/configuration,
while direct calls to its `main()` retain the enclosing process sinks.
`base.log.process` owns the process-level sinks and their idempotency guard;
`base.telemetry.process_logging` owns the long-running service entry point.

The lightweight entry declares only its own `prepare_process_logging`
operation. The compatible `base.log.logger` access borrows Loguru's unchanged
logger; it is not an Meiva definition owner or a completed public-contract
migration of logger consumers.

## What is it

`base/log/process.py` is the concrete process logging owner spanning kernel / gateway / SDK subprocesses / all daemons. A global loguru logger singleton, with per-process entry `init_*` called once to bind process-level fields (`agent_id`) and assemble sinks. All `from base.log import logger` get the same logger that automatically carries these fields.

`agent_id` comes from an explicit caller or the process startup binding. Shared services default to the `-` sentinel; exec subprocesses bind their own agent. `logger.bind(agent_id=N)` and `telemetry.emit(..., agent_id=N)` provide explicit attribution. Business audit, cancellation and lifecycle operations still require their explicit owner; ordinary logging is not an identity source.

Logs stay on the machine that wrote them. A structured event (`base.telemetry.emit`) is one more log line: the record carries `event`, `event_category`, `event_source` and `event_attributes` in its `extra`, and the line lands in the process's own log file like any other. Nothing exports logs or events off the machine, and no database table holds them.

## Core Responsibilities

### Three process entry points
- `init_subprocess_logger(agent_id, home)` (`base.log.process`) — exec subprocess: **only** file sink, no stderr (subprocess stderr is captured by the parent and injected as exec_output fed to the LLM; framework logs on stderr would pollute the agent context). Writes `agent-{N}.log`.
- `init_gateway_process(name, *, machine_reader, image, home)` (`base.telemetry.process_logging`) — every long-running daemon (ops, watchdog, the desktop sidecars, ...): stderr + `<name>.log`, then one `service_started` line naming the pid, the loaded commit and the machine; each daemon has its own `<name>.log` for easier postmortem. The image is any object with a `sha` (`LoadedImage`); production passes `base/native_process/loaded_commit.py`'s `LoadedCommit`.
- Every entry passes the `home` it resolved; the file sinks write under `<home>/logs/`.
- The agent host (`services/agent_runner/agent_host/invocation/host_runtime/__main__.py`) uses none of these: it opens one [flat JSON file](sinks.md#the-flat-json-file), `<host home>/logs/host.jsonl`, plus the stdlib intercept, and writes no log record to stderr. See [host logs](../../../services/agent_runner/agent_host/lifecycle/docs/host-local.md#logs-and-stdio).
- All are **idempotent** (`init_done` guard): `logger.add` is not, and repeated calls (a watchdog reusing healthcheck every 60s) would accumulate sinks until fd exhaustion (errno 24).

### Sink types
stderr and a rotated JSONL file (plus the flat JSON file the agent host writes), and how every sink is registered: [log sinks](sinks.md).

### Key mechanism
- No sink uses loguru's `enqueue=True`: it uses `multiprocessing.SimpleQueue`, which allocates POSIX named semaphores; when an agent is SIGKILLed (routine operation) they leak permanently, eventually hitting `kern.posix.sem.max`, after which new agent startups fail with errno 28. Every sink writes synchronously on the logging thread.

## Where to look

A process's lines are in its own file, `$MEIVA_HOME/logs/<name>.log` (the agent host's in
`host.jsonl`). The CLI opens no sinks: CLI `print()` output remains stdout/stderr and belongs to
its launch owner's log.

**Crash diagnosability**: every daemon wraps `asyncio.run(main())` in a top-level
`except Exception` that `logger.exception(...)`s before re-raising, so a crash
leaves a traceback in the file instead of vanishing into terminal scrollback.

## Retention

A log file rotates by size and its rotated copies expire by age ([log sinks](sinks.md)). The
usage ledger (`llm_usage_ledger`) keeps since-birth usage independent of log retention.

## Notes

- `agent-{N}.log` is the only file co-written by several processes (the exec subprocesses of agent N use O_APPEND atomic append, single-line JSONL < PIPE_BUF 4KB won't interleave); `enqueue=False` is deliberate (see semaphore leak above).
- Agent graph `node_enter` / `node_exit` / timeline snapshot logging in `agent/graph/node_log/` (agent domain) are merely consumers of this module's logger.

## Key Dependencies

- `base/telemetry/emitter.py` — `emit()`, the structured-event line on top of this logger
