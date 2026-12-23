# Tech-debt ledger

> Living tech-debt ledger. Current inspection rules and automated owners live in
> [technical-debt guidance](../../docs/conventions/engineering/tech-debt.md).
> The single "what debt is open now" view. Forward-looking (what we intend to
> fix) → lives in `future/`. Entries are agent + human maintained: humans
> set `wontfix`, and the sweeper must never re-add a `wontfix` item. Resolved
> items are deleted, not archived here — resolution history lives in git.

This is the single register for debt from every mechanism; do not create a
parallel ledger. A new mechanism, including a cap-domain "exit" registration,
records an ordinary fingerprinted entry here with its own class. PRs that
knowingly introduce debt register it here through the PR template, and a
requested reconciliation checks this ledger.

<!-- watermark: last-swept-date=2026-10-19 -->

## Entry format

Each open or wontfix item is one `###` block keyed by a stable fingerprint, so a
reconcile pass can match it across runs:

    ### <fingerprint>
    - **class**: deps | docs-aging | fail-fast | inline-marker | dead-code | boundary | skill-desc | docstring-budget | locality
    - **status**: open | wontfix
    - **evidence**: file:line refs / command output; for `boundary`, the named
      files+symbols and one line on why it is a smell
    - **first-seen**: YYYY-MM-DD (PR #NNN)
    - **last-verified**: YYYY-MM-DD

Fingerprint convention: `<class>:<file>:<symbol>` for localized classes; a short
human-readable `<class>:<slug>` for `boundary` (spans files, no single symbol).
Mechanisms may add structured bullet fields beyond this base set (for example,
cap-domain exits use `exitType`, `expires`, and `approver`); readers ignore unknown fields.

## Retired guarantees

The PTY whole-tree disappearance/proof requirement is retired by the user
[decision of 2026-10-07](../../docs/decisions/runtime/processes/sessions/2026-10-07-pty-best-effort-closure.md).
Do not reopen it as an implementation defect or infer it was fixed by passing
reruns. This decision does not establish the root cause of any shell termination
or OS stall. The job-readiness entry below retains its narrower
fixture scope.

## Open

### boundary:pty-kill-verdict-job-readiness
- **class**: boundary
- **status**: open
- **evidence**: Re-verified 2026-10-19. `tests/components/meiva/sdk/support/sessions/tests/test_pty_backend.py:251:test_kill_session_with_verdict_reports_whether_work_was_cut_short` waits for the exact job (`wait_for_job(shell_process(...), ["sleep", "300"])` at `:264`, imported from `meiva/support/sessions/pty/tests/job_wait.py:wait_for_job` at `:33`), so the missing intended-job precondition stays repaired and the real kill/verdict assertion is unchanged. The cross-reference in the previous evidence is stale: `meiva_meta_harness/pty_sessions/tests/test_sessions.py::test_kill_a_session_with_work_reports_interrupted` was removed ("Simplify PTY closure to bounded best effort", 2026-10-06) together with the retired whole-tree proof, so the backend test is now the only kill/verdict case. A failure with verdict `(True, "forced", False)` on a child whose identity is never captured has no proven cause: do not infer a production membership defect from it.
- **first-seen**: 2026-10-06
- **last-verified**: 2026-10-19

### boundary:exec-node-runner-test-seam
- **class**: boundary
- **status**: open
- **evidence**: The exec-family telemetry attribution (`exec` / `exec_failed` records carrying `agent_id`; the emit site is `meiva_harness/agent/graph/exec/node.py:399`) shipped with the llm-side injected test only (`meiva_harness/agent/graph/llm/tests/test_turn_end_attribution.py`); the exec-side case was omitted — injecting a fake runner means monkeypatching `meiva_harness.agent.graph.exec.node.run_agent_code` around the private `_exec_node_impl`, and `meiva_harness/agent/graph/exec/tests/meizel.toml:16 [debt.first-party-patch]` ratchets every existing patch site (`test_cross_agent_findings.py:68`, `test_exec_attach_drain.py:95,136`, ...), so a new one may not be added. The PR states the fix and the priority: "Tech debt (P3): the exec path's injected test needs a public seam for the runner ... a seam is its own change." Not registered in this ledger at merge time.
- **first-seen**: 2026-10-18
- **last-verified**: 2026-10-19

### deps:playwright-1.62to1.64
- **class**: deps
- **status**: open
- **evidence**: `uv pip list --outdated` (worktree venv, 2026-10-19) reports playwright 1.62.0 -> 1.64.0, and PyPI's JSON API confirms 1.64.0 is the latest release; `uv.lock` pins 1.62.0. Chromium follows the wheel — `.github/workflows/ci.yml:2004` installs it with `uv run playwright install chromium` and `cache-warm.yml` warms the same `~/.cache/ms-playwright` cache keyed on the `uv.lock` hash — and no `PLAYWRIGHT_VERSION`, Dockerfile pin or npm playwright dependency remains, so the bump is the wheel alone.
- **first-seen**: 2026-09-21
- **last-verified**: 2026-10-19

### inline-marker:scripts/lint/host_platform_marks.py:baseline
- **class**: inline-marker
- **status**: open
- **evidence**: `scripts/lint/baseline/host_platform_marks.json` freezes 84 unmarked host reads in 49 test files that predate `lint-host-platform-marks` (`sys.platform` / `Host.system()` / `Platform.current()` reads and ambient `shutil.which` lookups). The baseline only shrinks: a file may go under its count, never over, `--write-baseline` lowers it after a repair, and the file plus this entry go when it empties. The macOS-only `meiva_meta_harness/desktop/permissions_helper/tests/` and the tool-availability `shutil.which(...) is None` skips are the bulk of it.
- **first-seen**: 2026-10-21
- **last-verified**: 2026-10-21

### boundary:base-tests-private-dependency-api
- **class**: boundary
- **status**: open
- **evidence**: base tests read private names the dependencies and the telemetry pipeline do not type, each with a `# pyright: ignore` and a `meiva:note`: langchain_openai 1.6.2 private helpers `_create_usage_metadata_responses` (`meiva_harness/lm/tests/packages/lm/providers/test_openai_cache_write_pricing.py:9`), `_construct_lc_result_from_responses_api` and `_convert_responses_chunk_to_generation_chunk` (`meiva_harness/lm/tests/packages/lm/providers/test_openai_fast.py:7`, `:8`), their unparameterized `dict` parameters; the `_get_request_payload` method of ChatOpenAI and ChatAnthropic (`meiva_harness/lm/tests/packages/lm/test_fast_services.py:70`, `:92`). The tests exercise the real wire conversion, which has no public entry. Revive when a public conversion entry exists; each site is then a typed call.
- **first-seen**: 2026-11-03
- **last-verified**: 2026-11-03

### boundary:tests-leak-guard-raw-signal-module
- **class**: boundary
- **status**: open
- **evidence**: `tests/fixtures/leak_guard.py` reads signal handlers through the C module `_signal.getsignal` directly (the `signal.getsignal` wrapper costs three Python frames per signal and per read, and the guard reads them around every test). The `_signal` module ships no stub, so the import carries its original `# pyright: ignore[reportMissingImports]` and the callable is typed by a cast (`_getsignal = cast("Callable[[int], Any]", _signal.getsignal)`). Revive when the stdlib stubs cover `_signal`, or when the guard's read is cheap enough to go through `signal.getsignal`; the ignore then goes.
- **first-seen**: 2026-11-03 (top-level tests/ promotion)
- **last-verified**: 2026-11-03
