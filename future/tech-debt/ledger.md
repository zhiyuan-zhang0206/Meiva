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

<!-- watermark: last-swept-date=2026-12-24 -->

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

## Open

### deps:playwright-1.62to1.66
- **class**: deps
- **status**: open
- **evidence**: `uv.lock` pins playwright 1.62.0, and PyPI's latest is 1.66.1 on 2026-12-24. Chromium follows the wheel: `.github/workflows/ci.yml` and `cache-warm.yml` install it with `uv run playwright install chromium` and key the browser cache on the `uv.lock` hash. No other pin exists, so the bump is the wheel alone.
- **first-seen**: 2026-09-21
- **last-verified**: 2026-12-24

### boundary:lm-tests-private-dependency-api
- **class**: boundary
- **status**: open
- **evidence**: provider tests call private names of their dependencies: `_get_request_payload` of the LangChain chat models (`meiva_harness/lm/tests/packages/lm/test_fast_services.py`, `meiva_harness/lm/providers/anthropic/tests/test_build.py`) and `langchain_google_genai.chat_models._parse_chat_history` (`base/log/tests/test_genai_no_parts_warning_filter.py`). They exercise the real conversion to the wire, which has no public entry. `meiva_harness/lm/compat/anthropic_thinking.py` and `meiva_harness/lm/providers/anthropic/prefix_recovery.py` override the same method in production. Revive when a public conversion entry exists.
- **first-seen**: 2026-11-03
- **last-verified**: 2026-12-24

### boundary:tests-leak-guard-raw-signal-module
- **class**: boundary
- **status**: open
- **evidence**: `tests/fixtures/leak_guard.py` reads signal handlers through the C module `_signal.getsignal` directly (the `signal.getsignal` wrapper costs three Python frames per signal and per read, and the guard reads them around every test). The `_signal` module ships no stub, so the import carries its original `# pyright: ignore[reportMissingImports]` and the callable is typed by a cast (`_getsignal = cast("Callable[[int], Any]", _signal.getsignal)`). Revive when the stdlib stubs cover `_signal`, or when the guard's read is cheap enough to go through `signal.getsignal`; the ignore then goes.
- **first-seen**: 2026-11-03 (top-level tests/ promotion)
- **last-verified**: 2026-12-24

### boundary:conversation-read-without-deadline
- **class**: boundary
- **status**: open
- **evidence**: a conversation's first page and its older pages (`client.timeline` in `ui/web/src/app/live-conversation/view.tsx`) pass only the query's cancel signal to `fetch` (`readSigned` in `ui/web/src/lib/transport/host/api.ts`). A Host that accepts the request and never answers leaves the loading ring turning, and the first read's retry never starts because the promise does not settle. Sending (`SEND_TIMEOUT_MS`) and the agent list (`LIST_IDLE_MS`, both in `ui/web/src/lib/transport/host/`) have a bound. Repair: one bound in the shared read, covering the response body too.
- **first-seen**: 2026-12-24 (left over from the conversation-flow plan)
- **last-verified**: 2026-12-24
