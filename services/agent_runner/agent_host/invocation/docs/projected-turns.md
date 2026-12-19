# Projected turns (step 9)

The projected-turn cache replaces the `host_turns` journal at step 9. One immutable row per closed
input-bearing turn lives in `agent.db`, keyed by the provider record or checkpoint identity, with the
inbox inputs the turn consumed and the work steps it produced. The provider record or checkpoint
stays the truth; the cache is rebuildable from it. The projection never becomes a second source of
truth: a rebuild discards the session's cache and re-reads the record.

## Tables

`host_turn_projection.ensure_projection_schema` installs the publication/timeline schema and then
creates the projection tables:

- `host_projected_turns`: `turn_key`, `status` (`completed` / `failed` / `interrupted`),
  non-null record/checkpoint identity JSON (`ProjectedTurnResult`, no proof digest), nullable
  `publication_id`, `failure_reason`, `failure_detail`, `started_at`, `ended_at` and
  `projection_version`. `result_turn_key` includes `checkpoint_id` for the Meiva harness
  (`meiva:<session>:<provider_turn>:<checkpoint>`), so a changed checkpoint cannot collide with an
  existing turn. `failure_reason` is a strict `ProjectedTurnFailure` enum checked by the DDL:
  `not_submitted`, `interrupted`, `execution_uncertain`, `daemon_restart` and `provider_failed`.
- `host_projected_turn_inputs`: `inbox_id -> turn_key` with input order, so merged or queued
  inputs share the turn and reply that consumed them.
- `host_projected_work_steps`: the turn's ordered `TimelineItem` cache with a foreign key to
  `host_projected_turns`; live work and record replay both write it by `(turn_key, item_id)`.
- `host_projection_gaps`: an unreadable record or checkpoint range, with its raw-record reference
  and detail, recorded without blocking the inbox or the CLI.

`has_projection_schema` requires all four tables; every read path tolerates an absent or partial
schema and every writer installs it in the caller's transaction. Schema creation stays lazy
alongside `host_turns`/`host_cli_turns` for S9.2a; S9.2b's cutover installs the same schema from
every live path.

## Publications and transactions

Automatic reply publications use the shared automatic reply domain key owned by
`host_turn_store.REPLY_PUBLICATION_DOMAIN` and are written through `append_publication_reference`,
the single integration point with the stored timeline sequence writer. A new publication allocates
one `agent_timeline_row(kind='reply')` in the same transaction; replay allocates neither a second
publication nor a second sequence row. Publications bind to a completed turn once and never change.
`attach_projected_reply_publication` validates that the operation id names the turn's primary
(ordinal 0) inbox input; a secondary or foreign input is rejected. A rebuild keeps an existing
binding by re-resolving the primary input's publication source key against `agent_publications`.

Every multi-statement writer (`write_projected_turn`, `write_projected_work_step`,
`write_projected_reply_publication`, `attach_projected_reply_publication`,
`record_projection_gap`, `clear_projected_session`, `persist_record_scan`) requires the caller's
transaction. Production callers use the autocommit `write_transaction`; a failed statement inside
the transaction leaves no turn, publication or timeline row behind. `follow_external_record`
clears a rebuilt session once through `persist_record_scan`, which clears by session independently
of whether the scan produced any turns.

## Failure vocabulary and S9.3 UI mapping

`status` is `completed`, `failed` or `interrupted`; `completed` carries no failure fields and
`failed` requires a `failure_reason`. `provider_failed` is a provider turn that closed in error
and keeps the provider's error text in `failure_detail`. For S9.3, map `failed`/`provider_failed`
to the generic failed-turn rendering with `failure_detail`, `failed`/`not_submitted` to the
existing `hostSendNotSubmitted` input marker, `failed`/`interrupted` and
`interrupted`/`interrupted` to the interrupted marker, and keep `execution_uncertain` and
`daemon_restart` for the existing reconciliation copy.

## One parser per record format

Each harness keeps one record parser, and the projector consumes it:

- Claude Code: `base/lm/harness/claude/transcript` parses rows and builds the turn ledger;
  `provider/claude_record.py` owns the turn identity (`cli_turn_id` for CLI-origin turns and the
  opening-input uuid for input turns), evidence builder, validation via `inspect_claude_rows` and
  closing-row/session checks, and the scan. The shared parser attributes every `mergedSendUuids` wire
  id to its turn in record order.
- Codex: the base rollout/projection parser builds and closes turns;
  `provider/codex_projection.py` shares `provider/codex_record.py`'s canonical/regular-record
  checks, session header validation, unique-stop check, `codex_record_input_keys` and
  `inspect_codex_rows` verification.
- Antigravity: `base/lm/harness/antigravity/transcript/parse.py` parses rows and classifies system
  messages; `provider/agy_projection.py` groups turns, validates completed turns with
  `read_agy_reply_blocks` and the input-ledger/steered-row checks in `provider/agy_record.py`, and
  keeps the record's native stop reason when present. CLI-origin turns are only opened by a
  classified background notice.

An unreadable record, malformed per-turn evidence or bad timestamp becomes a `ProjectionGap`; the
valid turns of the same session still project. Missing `host_inbox` attribution for a scanned input
also becomes a gap when `now` is available to the follower. `read_projected_reply`,
`read_projected_work` and `read_projected_input_timestamp` treat an unreadable record as `None`, so
a bad record never breaks a timeline read.

## Writers and readers

- `host_turn_projection.py`: the public door for the store's writer/reader API and the
  identity-based reply/work/timestamp helpers (`ProjectedTurnEvidence`). The record/checkpoint
  identity model accepts either an external record identity or a Meiva Harness checkpoint identity;
  the concrete checkpoint reader stays with the Meiva Harness driver until its settlement hooks in.
- `settlement/projection_store.py`: the SQLite schema, immutable turn/input/work/publication/gap
  writers, read helpers and publication binding.
- `external/host_projection.py`: the Claude Code, Codex and Antigravity record follower
  (`follow_external_record`, `scan_external_record`) and record reader (`ExternalRecordReader`).
  `ExternalRecordReader` caches the parsed session context/analysis and evidence per session, so
  following a session and replaying each turn's work reads and parses the record once rather than
  once per turn; per-turn reply reads use the bounded sealed spans. A closed turn with inputs is
  projected; a CLI-origin turn without inputs remains for the existing `host_cli_turns` writer.

## Sequencing

This slice builds the store, followers and read API alongside the existing `host_turns` path. Live
readers and writers stay on `host_turns`; the cutover in S9.2b switches them and deletes the old
readers. No production path reads both stores.
