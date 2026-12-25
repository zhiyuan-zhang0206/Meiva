# Harness Lab

Local, zero-cost, stdlib-only tooling for testing and recording external CLI harness behavior
against a programmable Fake LLM API server.

## Components

- `scenarios.py`: Declarative synthetic scenarios (all prompts, model output, tool calls, and
  errors are synthesized in code so no real user or production text ever enters a recording).
  - Core scenarios: `multi_block_thinking`, `non_streaming_fallback`, `tool_use_and_steer`,
    `parallel_tool_calls`, `api_error_400`, `api_error_429`, `model_not_found`,
    `slow_stream_interrupt`.
  - Fault-matrix scenarios: `api_error_429_transient` (429 + `Retry-After` + rate-limit headers
    then recover), `api_error_500_mid_session`, `api_error_502_mid_session`,
    `api_error_529_overloaded`, `mid_stream_tcp_reset` (truncated SSE before `message_stop` /
    `response.completed` then recover), `context_compaction_resume`,
    `parallel_tool_error_recovery`, `control_char_prompt` (PR #216), and
    `interleaved_sse_notifications` (PR #234).
- `fake_llm.py`: Thread-backed HTTP/SSE server bound to `127.0.0.1` supporting:
  - `POST /v1/messages` (Anthropic Messages API, SSE and non-streaming JSON)
  - `POST /v1/messages/count_tokens`
  - `POST /v1/responses` (OpenAI Responses API, SSE and non-streaming JSON, auto-mapping `Bash`
    to `exec_command` when the caller advertises `exec_command`)
  - `POST /v1/chat/completions` (OpenAI Chat Completions API, SSE and non-streaming JSON)
  - `GET /health`
  - Per-step HTTP error injection with `Retry-After` and custom rate-limit headers, mid-stream
    SSE truncation, and interleaved extra SSE events.
- `agy_fixtures.py`: Deterministic sanitized Antigravity (`agy` 1.6.4) fixture generator and
  verifier covering transient retries (PR #239), blank terminal planner failures (PR #225),
  exhausted retry chains, nested subagent/timer/crash tails, corrupt JSONL restart recovery,
  control-byte prompt round-trips (PR #216), and display/hide visibility split with system wake
  filtering.
- `fixtures/`: Compact sanitized Golden Replay Fault Matrix bundles (23 scenarios across
  `claude/`, `codex/`, and `antigravity/`, total < 200 KB) replayed offline in real SQLite
  `agent.db` by
  `meiva_meta_harness/agent_host/invocation/tests/record_recovery/test_golden_fault_matrix.py`.
- `sanitize.py`: Deterministic sanitizer and leak detector (`find_leaks`) that remaps UUIDs
  (including prefixed `retained_<uuid>`), provider IDs (`msg_`, `toolu_`, `call_`, `resp_`,
  `rs_`, `fc_`, `ctc_`, `ctco_`), ISO-8601 and epoch timestamps, signatures, emails, API keys
  (`sk-`, `rk-`, `pk-`, `AIza`, `ya29.`), and machine-local paths/usernames/hostnames while
  keeping references consistent across `stream.jsonl` and `record.jsonl`.
- `record_cli.py`: Drives local `claude` or `codex` CLIs in an isolated temporary `HOME`, config
  directory, and workspace at $0 API cost, sanitizes outputs, and verifies transcripts through
  Meiva's `EntryParser` and `Projector`.
- `transcript_dataset.py`: Strict loader for external transcript datasets stored as either a local
  directory (`manifest.json` + JSONL files) or a `.zip` archive. Safely extracts archives into a
  temporary directory with zip-slip, symlink, duplicate-entry, and extraction-size guards and
  cleans up automatically on exit. Supports `--dataset <path>` or `MEIVA_TRANSCRIPT_DATASET`.
- `synthetic_giants.py`: Deterministic zero-PII generator that builds multi-megabyte synthetic
  Claude Code and Antigravity transcripts (8.5–10 MiB single-line base64/tool rows, multi-compaction
  histories with sub-agent JSONLs exceeding `CATCH_UP_BYTES`, and Antigravity transcripts crossing
  `MAX_SCAN_BYTES` with `truncated_fields` and `CHECKPOINT` rows) plus a `TimelineStoreV4`
  5,000+ row fixture.
- `transcript_stress.py`: Replays synthetic or external datasets through Meiva's production readers
  (`ClaudeRecordReader`, `CodexRecordReader`, `AntigravityRecord`, `IncrementalTranscriptReader`,
  `DescendantTranscriptTracker`, `SubagentRecords`, `EntryParser` + `Projector`, and real SQLite
  `agent.db` via `TimelineStoreV4`). Validates `projection_gap == 0`, O(delta) incremental tailing,
  idempotent re-reads, and emits sanitized Markdown/JSON scorecards without printing raw transcript
  content.
- `collect_dataset.py`: Packages user-supplied transcripts into an external directory or `.zip`
  archive with a generated `manifest.json` (plus optional `--sanitize` via `sanitize.py`). Fails
  closed if `--out` resolves inside the repository working tree or any of its worktrees.

## Giant-transcript stress pipeline

Synthetic CI mode (zero real data, generates into a temporary directory and removes it on exit):

```bash
.venv/bin/python -m scripts.harness_lab.transcript_stress --synthetic --scale small
.venv/bin/python -m scripts.harness_lab.transcript_stress --synthetic --scale full --format json
```

External dataset mode (directory or `.zip` archive outside the repository):

```bash
.venv/bin/python -m scripts.harness_lab.collect_dataset \
  --case sample_claude:claude_code:/path/to/session.jsonl \
  --case sample_agy:antigravity:/path/to/transcript_full.jsonl \
  --sanitize \
  --out /path/outside-repo/transcripts-v1.zip

MEIVA_TRANSCRIPT_DATASET=/path/outside-repo/transcripts-v1.zip \
  .venv/bin/python -m scripts.harness_lab.transcript_stress
```

Dataset `manifest.json` schema:

```json
{
  "version": 1,
  "cases": [
    {
      "id": "example_case",
      "harness": "claude_code",
      "path": "cases/example_case/main.jsonl",
      "description": "Short description",
      "subagents": ["cases/example_case/subagents/agent-a001.jsonl"],
      "expected_min_turns": 1
    }
  ]
}
```

## Recording a new scenario

```bash
.venv/bin/python -m scripts.harness_lab.record_cli \
  --provider claude \
  --scenario non_streaming_fallback \
  --verify \
  --output /tmp/lab-out
```

Without `--output`, sanitized data stays in memory and nothing is written to disk.

For Codex:

```bash
.venv/bin/python -m scripts.harness_lab.record_cli \
  --provider codex \
  --scenario multi_block_thinking \
  --verify
```

`record_cli.py` launches `claude` with `--bare` and an isolated `CLAUDE_CONFIG_DIR`, and `codex`
with an isolated `CODEX_HOME` pointing at `http://127.0.0.1:<port>/v1` (`wire_api = "responses"`).
Neither mode reads or modifies real user settings or credentials. Note that `codex exec` `0.180.0`
stamps `task_started.turn_attribution.turn_trigger = "exec"`, whereas `codex app-server` `0.180.0`
(used in production) stamps `null`; `test_golden_fault_matrix.py` normalizes that single field
when replaying `codex exec` captures through `codex_record.py`.

## Pre-upgrade CLI check

Before upgrading `claude` or `codex`, run the relevant scenarios with `--verify`:

```bash
for s in multi_block_thinking non_streaming_fallback api_error_400; do
  .venv/bin/python -m scripts.harness_lab.record_cli --provider claude --scenario "$s" --verify
done
```

`--verify` exits non-zero if Meiva's `EntryParser` + `Projector` emits `UNKNOWN_TYPE`,
`MISSING_FIELD`, or `ORPHAN_RELEASED`, or if any forbidden machine-local term survives
sanitization.

## Preventing leaks

- Never record against a real provider or copy un-sanitized transcripts into the repository.
- Always pass `--verify` and review any `--output` directory before committing a fixture.
- Keep `record_cli.py` out of PR CI; CI runs only offline unit tests and the real-DB Golden
  Replay suite (`meiva_meta_harness/agent_host/invocation/tests/record_recovery/test_golden_replay_db.py`).
