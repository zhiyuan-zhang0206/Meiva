# Runtime Protocol: Time and Turns (Specification)

Author: #405 | Date: 2026-12-04 | User-approved (question #3638: proceed per plan; question #3639: Definition A for elapsed timers).
Revisions:
- 2026-12-04 14:28: Historical rows use NULL to represent unknown timing (no placeholder values, no extra boolean flag column).
- 2026-12-04 14:20 (after PR #9498 review): Unified the block start-time rule in Section 3 into a single rule, added turn-end vs. status-transition ordering in Section 4, clarified empty-block start and Worked values in Section 6, rewrote Section 7 around a single sync algorithm, strengthened I3 and added I8 in Section 8.

Background and evidence: `reports/runtime-protocol-review-20261204.md`. This document is the single source of truth for implementation and review; future protocol PRs are reviewed against it.

## 1. Summary

Every agent has a single runtime event stream written exclusively by the host process (`agent host`) that drives its turns. Every block and every event in the stream carries server-side timestamps; turn start and turn end are ordinary timestamped events. The frontend is a pure projection: it neither records timestamps nor infers turn boundaries.

## 2. Clock

- All timestamps are produced by the **agent host driving the turn**, in UTC, RFC 3339 format, with millisecond precision. The browser never originates timestamps, and the gateway never synthesizes timestamps on read.
- External harness session files carry per-line timestamps written on the same machine and clock as the host; persistence may use them directly.
- The browser computes clock skew once from `server_now` in the page response, and thereafter treats "now" as `local_clock + skew`.

## 3. Wire Contract (New Fields)

| Shape | Additions | Notes |
|---|---|---|
| Live blocks: SSE `TimelineDraft`, snapshot `ActiveDraftBlock` | `started_at` (required), `ended_at` (`null` while in progress) | The frame where `done` becomes `true` must carry `ended_at` |
| Persistent events: `agent_runtime_events` rows, `RuntimeEventV2` envelope | `started_at`, `ended_at` (required for all new writes; nullable for historical rows written before the time protocol, see below) | Instantaneous events (`turn_opened`, `turn_ended`, `input`, `harness_switch`, etc.) have `started_at == ended_at` |
| Page response `TimelinePage` | `server_now`, `active_turn_started_at` (`null` when no turn is active) | |

**Block start-time rule (single rule)**: `started_at` is the instant when the work began.
- Model-produced blocks (`reasoning`, `reply`, `tool_call`): start when the model resumes work, i.e., the `ended_at` of the immediately preceding event in the same turn. `turn_opened`, `input`, and visible `reply` all count as a "preceding event", so the first block of a turn naturally starts at `turn_opened` without a special case.
- Tool outputs (`tool_result`): start when the corresponding tool call was emitted (that `tool_call`'s `ended_at`).
- The final block of a turn ends when the turn ends: its `ended_at` takes the `turn_ended` timestamp written by the host (some harness session files do not record a completion timestamp for the final block).
- Consequently, blocks within a turn have no gaps between them, and both the live path (host observation) and the persistence path (per-line session-file timestamps) derive the same timestamps using the same rule.

**Historical rows**: `NULL` represents unknown timing; no placeholder values are written and no extra flag column is added. The migration adds two nullable `TIMESTAMPTZ` columns together with `CHECK (started_at IS NOT NULL AND ended_at IS NOT NULL AND ended_at >= started_at) NOT VALID`: the database enforces non-null ordered timestamps on every new write without validating legacy rows or rewriting the table. A one-time idempotent backfill operation then derives and updates real timestamps for resolvable historical rows using the rule above; unresolvable rows remain `NULL` and are reported in an inventory grouped by agent, date, and reason. Frontend behavior: items without timestamps omit per-item durations; work-block boundaries are computed from the timed items inside the block, omitting the timer if no item in the block has timestamps.

Removals: delete the `phase_changed` event kind and `phase` field (zero writers across the repo; unused by the frontend). Body duration fields that become unread (`reasoning_ms`, `exec_ms`, `code_elapsed_ms`, `model_call_ms`, etc.) are deleted in the same PR that updates the last reader, leaving no compatibility tail.

## 4. Turn Boundaries: Single Writer

- **The host driving the turn is the sole writer.** It writes `turn_opened` when submitting input to the model, and writes `turn_ended` **immediately** when the provider turn completes, faults, or is interrupted—without waiting for the next turn or for the driver loop to exit.
- Write failures must not be silent: log a warning, and let the next admission or recovery pass backfill `turn_ended` (with `ended_at` set to the last known event timestamp of that turn).
- Record recovery no longer invents turn numbers or writes turn boundaries of its own; it attaches content to the turn already opened by the host. Unclosed turns left behind by a process crash are closed by recovery calling the same close-turn helper.
- **Reader definition of "turn in progress"**: an unclosed `turn_opened` exists AND the agent's status is `running`. If either condition is false, no turn is in progress.
- **Close the turn before changing status**: before the host transitions an agent's status to non-`running`, `turn_ended` for the current turn must already be written, and the live `done=true` frame carrying `ended_at` for the final block must already be emitted.
- **Harness switch**: in the same transaction that opens the new epoch, write a `harness_switch` event, advance the event stream's epoch, close the old epoch's binding, and create the new epoch's binding.

## 5. Native and External Parity

Native agents and external harnesses share the same block-tracking logic: both stamp timestamps, mark `done` on completion, and publish draft snapshots. Differences between the two paths are permitted only at the layer that reads model output.

## 6. Elapsed Timers (Definition A, proposed 2026-11-21, confirmed 2026-12-04)

A work block is the segment on the timeline between two primary entries (user messages and user-visible replies).

- **Working** (the block is last and a turn is in progress) = `now - first_item.started_at`.
- **Worked** = `last_item.ended_at - first_item.started_at`. If the data is temporarily incomplete (the last item does not yet have `ended_at`), use the latest known server timestamp in the block (`ended_at` if present, otherwise `started_at`); V2 never renders a bare Working / Worked label without a duration (except when the entire block consists solely of untimed historical rows).
- When the block is last, a turn is in progress, and the block contains no items yet: start from `max(active_turn_started_at, last_timeline_item.ended_at)`. By the Section 3 rule, when the next item arrives its `started_at` equals that exact instant, so the timer never jumps. The first block of a turn, a block after a visible reply, and a block after a mid-turn user message all follow this same rule.
- Across multiple turns that contain no visible reply, the work block does not split; its timer is the wall-clock duration from the first item to now (including intervening waits).
- Per-item durations: `Thought for` / `Ran in` = `ended_at - started_at`; while in progress = `now - started_at`. Whether a live block is in progress is determined by `done`, never inferred from a missing `ended_at`.

Frontend removals: browser-recorded block start timestamps, fallback start-time chains (user message time, V1 `liveAnchorAt`, component mount time), active-segment summation, and `model_call_ms` overrides.

## 7. Joining the Live Stream and Dropped Frames (Single Sync Algorithm)

Initial load, switching agents, SSE reconnect, and `delta_seq` gaps all follow the same path (snapshot + sequenced deltas):

- Each block tracks its `applied_delta_seq`. On receiving a frame: if `delta_seq <= applied`, drop; if `delta_seq == applied + 1`, apply; if greater, buffer it for that block and schedule a page refetch.
- When the page returns, overwrite the block's text and sequence `S` from the snapshot (whenever `S >= applied`), then apply buffered frames with `delta_seq > S` in order. If the first buffered frame is still `> S + 1` (snapshot lags behind the live stream; the host writes snapshots every 0.5 seconds), schedule another refetch after one snapshot interval.
- Refetches enforce a minimum interval; frames arriving during an in-flight refetch enter the buffer without loss.
- Once the stream stops, the view converges to the server's final state (`text`, `done`, `ended_at`) without requiring a page reload. Even if the final frame is dropped, both agent status changes and event-stream `head_seq` advances trigger a page refetch.
- Text is never cleared to empty at any point.

## 8. Invariants (Every Invariant Has an Executable Check)

| # | Invariant | Check |
|---|---|---|
| I1 | Every live block and every newly persisted event has `started_at`; `ended_at >= started_at`; within a turn, `ended_at` never moves backwards | Backend contract tests (Native, Claude Code, Codex, Antigravity) |
| I2 | For any block, live timestamps and persisted timestamps agree within 1 second (2 seconds for Antigravity, whose session-file timestamps have 1-second resolution) | Property test comparing the same session through both paths |
| I3 | Working / Worked timers never move backwards, reset to zero, or render without a duration across reload, agent switch, SSE reconnect, block completion, continued work after a visible reply, and turn end | End-to-end test recording every rendered header value across the full scenario (not sampling a few points). Pages and SSE frames are generated by backend code (scripted turn through real block tracking and page serialization), with CI checking fixture freshness against code |
| I4 | An agent not in `running` status has no active turn | API tests + production scheduled check |
| I5 | Every `turn_opened` eventually has a `turn_ended` with the same `turn_id` | Backend tests (including harness switch and crash recovery) + production scheduled check |
| I6 | Any turn containing a user-visible reply has a delivery receipt within 60 seconds of turn end | Production scheduled check |
| I7 | After switching harnesses in any order, the event stream epoch matches the current epoch and the next turn persists normally | Backend tests (`A->B`, `A->B->A`, switch after activation failure) + production scheduled check |
| I8 | Live-stream convergence: under arbitrary frame drops, duplicates, reordering, and stale snapshots, once the stream stops the frontend state equals the server's final state; continuous streaming bounds page-refetch request count | Frontend property tests against the real pool and store |

## 9. Phasing

- **Phase 1** (Sections 2-8 of this specification): server-side timestamps in protocol, single writer for turn boundaries, pure-projection frontend, executable invariant checks.
- **Phase 2**: persist completed external-harness blocks from the host mid-turn; demote record recovery to crash catch-up; delete V1 (`ReadTimelineSink` V1 branch, legacy frontend store, `timeline_snapshot`); simplify snapshot size caps and eviction rules.
