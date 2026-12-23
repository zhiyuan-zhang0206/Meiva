# Async-no-sync-blocking lint

`scripts/lint/async_no_sync_blocking.py` (pre-commit `lint-async-no-sync-blocking`) keeps
blocking work off an event loop: one sync database / subprocess / psutil call inside
an `async def` handler freezes every other request.

Flags, inside an `async def` body (not a nested `def` — presumed threaded):
DB connection/cursor/execute/fetch/commit/rollback calls, known sync DB
helpers and sync ops, process/session backend calls, filesystem calls,
`shutil.`/`subprocess.`/`psutil.` module calls, `os.system`, `time.sleep`,
and any bare `*_blocking`-suffixed helper (those exist to be wrapped in
`asyncio.to_thread`). Inline opt-out: `# async-blocking-ok: <reason>`.

Scope: `meiva_meta_harness/browser_http/` (the event-loop surface).

Parent: [scripts/lint](lint.md).
