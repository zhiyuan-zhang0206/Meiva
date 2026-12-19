# Projected turns (step 9)

The projected-turn cache replaces the `host_turns` journal at step 9. One row per closed
input-bearing turn lives in `agent.db`, keyed by the provider record identity, with the inbox
inputs the turn consumed and the work steps it produced. The provider record stays the truth; the
cache is rebuildable from it. The projection never becomes a second source of truth: a rebuild
discards the session's cache and re-reads the record.

## Tables

`settlement.projection_store.ensure_projection_schema` installs the publication/timeline schema
and then creates the projection tables:

- `host_projected_turns`: `turn_key`, `status` (`completed` / `failed` / `interrupted`),
  non-null record identity JSON (`ProjectedTurnResult`, no proof digest), nullable `publication_id`,
  `failure_reason`, `failure_detail`, `started_at`, `ended_at` and `projection_version`.
  `result_turn_key` is `<harness>:<session>:<provider_turn_id>`. `failure_reason` is a strict
  `ProjectedTurnFailure` enum checked by the DDL: `interrupted` or `provider_failed`.
  `ProjectedTurnResult.provider_status` carries the closed provider status (`refused`,
  `permission_denied` or `limit_reached`) when the provider reported one.
- `host_projected_turn_inputs`: `inbox_id -> turn_key` with input order, so merged or queued
  inputs share the turn and reply that consumed them.
- `host_projected_work_steps`: the turn's ordered `TimelineItem` cache with a foreign key to
  `host_projected_turns`; live work and record replay both write it by `(turn_key, item_id)`.
- `host_projection_gaps`: an unreadable record range, with its raw-record reference and detail,
  recorded without blocking the inbox or the CLI.

`has_projection_schema` requires all four tables; every read path tolerates an absent or partial
schema and every writer installs it in the caller's transaction. Schema creation stays lazy
alongside `host_turns`/`host_cli_turns` for S9.2a; S9.2b's cutover installs the same schema from
every live path.

A turn first projected `interrupted` because no writer remained and the record was still open is
provisional. When the record later closes the same turn, the row is replaced in place with its
closed status, result, timestamps and failure fields, its turn-specific projection gap is cleared,
and any existing `publication_id` is preserved. A closed turn is immutable.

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
of whether the scan produced any turns and installs a partial schema before clearing stale rows.

## Failure vocabulary and S9.3 UI mapping

`status` is `completed`, `failed` or `interrupted`; `completed` carries no failure fields and
`failed` requires a `failure_reason`. `provider_failed` is a provider turn that closed in error
and keeps the provider's error text in `failure_detail`; `interrupted` is an open turn whose
writer is gone or a turn the record left unclosed. For S9.3, map `failed`/`provider_failed` to the
generic failed-turn rendering with `failure_detail`, and `failed`/`interrupted` and
`interrupted`/`interrupted` to the interrupted marker.

## One parser per record format

Each harness owns one record parser, and the projector consumes it inside the record owner:

- Claude Code: the base `claude/transcript` parser feeds the shared `Projector`/`TurnLedger`
  once; `provider/claude_record.py` owns turn identity (`cli_turn_id` for CLI-origin turns and the
  opening-input uuid for input turns), observations, validation and reply/work/timestamp reads.
  The shared parser attributes every `mergedSendUuids` wire id to its turn in record order and
  ignores malformed wire ids.
- Codex: `provider/codex_record.py` loads the rollout once, parses it once through the base
  rollout parser, reuses `rollout_event_is_causal` and `rollout_parent_start`, validates completed
  turns with `codex_record_input_keys` and `inspect_codex_rows`, and reads replies, work and input
  timestamps from the same parsed analysis.
- Antigravity: the base `antigravity/transcript/ledger.py` folds rows through the shared
  `Projector`/`TurnLedger`; `provider/agy_record.py` maps the record's stop reason and the live
  ACP `TurnCompleted` witness through `agy_provider_status`, validates completed input turns with
  the journal and foreground-row checks, and reads replies, work and timestamps from the parsed
  analysis. An input turn's identity is its opening input-row offset (`agy:<offset>`); a
  CLI-origin turn uses `AGY_BACKGROUND_TURN<offset>`, so the identity is stable as the turn grows.

An unreadable record, malformed per-turn evidence or bad timestamp becomes a `ProjectionGap`; the
valid turns of the same session still project. A missing `host_inbox` attribution for a scanned
input also becomes a gap when `now` is available to the follower. A completed turn whose work
replay fails still projects, with a separate `work:<turn_key>` gap. `read_projected_reply`,
`read_projected_work` and `read_projected_input_timestamp` treat an unreadable record as `None`, so
a bad record never breaks a timeline read. Work replay and input timestamps resolve per turn from
the turn's primary input, so merged or queued secondary inputs read the same work and timestamp.

## Writers and readers

- `settlement/projection_store.py`: the SQLite schema, turn/input/work/publication/gap writers and
  read helpers, the scan persistence/rebuild and the publication binding.
- `host_turn_projection.py`: the identity-based read API (`ProjectedTurnEvidence`,
  `ProjectedTurnQuery`, `read_projected_reply`/`work`/`input_timestamp`). Callers import the store
  API directly from `settlement.projection_store`.
- `external/host_projection_reads.py`: the live timeline, read-turn, handoff and latest-reply
  reader. It joins `agent_timeline_row` with the projected-turn store, `host_cli_turns` and inline
  publications; settled rows resolve reply, work replay and input timestamps through
  `ProjectedTurnEvidence`, while queued and still-running rows read the live claim store.
- `external/host_projection.py`: the Claude Code, Codex and Antigravity record follower
  (`follow_external_record`, `scan_external_record`) and record reader (`ExternalRecordReader`).
  The follower scans once and reuses that parsed context for work replay. `ExternalRecordReader`
  caches the parsed context per session and compares its record signature before re-reading, so
  unrelated host inbox rows do not invalidate the cache. A closed input-bearing turn is projected;
  a CLI-origin turn without inputs is returned by the scan for the existing `host_cli_turns`
  writer but is not stored in `host_projected_turns`.

## Sequencing

The timeline cutover (`S9.3`) writes each completed turn into the projected-turn store and the
automatic reply publication in the settlement transaction, then serves the live timeline, read-turn,
handoff and last-message readers from `external/host_projection_reads.py` over the stored sequence. The old
`host_turns` timeline readers (`read_timeline_facts`, `timeline_entries`, `HostTimelineEntry`,
`latest_turn_with_reply`) are deleted. The claim/steer store still records running turns and their
live work until the delivery-service cutover.
