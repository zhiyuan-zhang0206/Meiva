# Harness Lab

Local, zero-cost, stdlib-only tooling for testing and recording external CLI harness behavior
against a programmable Fake LLM API server.

## Components

- `scenarios.py`: Declarative synthetic scenarios (all prompts, model output, tool calls, and
  errors are synthesized in code so no real user or production text ever enters a recording).
  - `multi_block_thinking` — thinking block plus hidden and displayed text blocks.
  - `non_streaming_fallback` — drops the first SSE stream before `message_stop` to trigger a
    non-streaming JSON retry.
  - `tool_use_and_steer` — emits a shell `tool_use` block, then handles the follow-up turn.
  - `parallel_tool_calls` — emits two parallel `tool_use` blocks in one assistant message.
  - `api_error_400`, `api_error_429`, `model_not_found` — structured HTTP error responses.
  - `slow_stream_interrupt` — sends the first SSE delta and blocks until released or disconnected.
- `fake_llm.py`: Thread-backed HTTP/SSE server bound to `127.0.0.1` supporting:
  - `POST /v1/messages` (Anthropic Messages API, SSE and non-streaming JSON)
  - `POST /v1/messages/count_tokens`
  - `POST /v1/responses` (OpenAI Responses API, SSE and non-streaming JSON)
  - `POST /v1/chat/completions` (OpenAI Chat Completions API, SSE and non-streaming JSON)
  - `GET /health`
- `sanitize.py`: Deterministic sanitizer and leak detector (`find_leaks`) that remaps UUIDs,
  provider IDs (`msg_`, `toolu_`, `call_`, `resp_`, `rs_`, `fc_`), ISO-8601 and epoch
  timestamps, signatures, API keys, and machine-local paths/usernames/hostnames while keeping
  references consistent across `stream.jsonl` and `record.jsonl`.
- `record_cli.py`: Drives local `claude` or `codex` CLIs in an isolated temporary `HOME`, config
  directory, and workspace at $0 API cost, sanitizes outputs, and verifies transcripts through
  Meiva's `EntryParser` and `Projector`.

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
Neither mode reads or modifies real user settings or credentials.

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
