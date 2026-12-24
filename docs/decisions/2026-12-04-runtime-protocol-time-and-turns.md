# Runtime Protocol: Time and Turns (Specification)

Date: 2026-12-04 | User-approved (Definition A for elapsed timers).
Revisions:
- 2026-12-04 15:40: Defined stable block identity, allowed paired null timestamps for recovery, and separated persistence of completed blocks from unrelated blocks still running.
- 2026-12-04 15:30 (after review): Made host observations the single source of block times, separated block completion from turn end, included turn markers in elapsed timers, strengthened I2 to exact equality, added I9, and assigned the turn boundary changes to a separate change.
- 2026-12-04 14:28: Historical rows use NULL to represent unknown timing (no placeholder values, no extra boolean flag column).
- 2026-12-04 14:20 (after review): Unified the block start-time rule in Section 3 into a single rule, added turn-end vs. status-transition ordering in Section 4, clarified empty-block start and Worked values in Section 6, rewrote Section 7 around a single sync algorithm, strengthened I3 and added I8 in Section 8.

This document defines the implementation and review criteria for changes to the runtime protocol.

## 1. Summary

Every agent has a single runtime event stream written exclusively by the host process (`agent host`) that drives its turns. Every block and every event in the stream carries server-side timestamps; turn start and turn end are ordinary timestamped events. The frontend is a pure projection: it neither records timestamps nor infers turn boundaries.

## 2. Clock

- All timestamps are produced by the **agent host driving the turn**, in UTC, RFC 3339 format, with millisecond precision. The browser never originates timestamps, and the gateway never synthesizes timestamps on read.
- **Observe time once.** The host records the time when the event happens. Live frames and persisted rows carry that same observation. Use external harness session-file timestamps only when a host observation is unavailable, such as recovery after a crash and historical backfill. Files can lack timestamps such as Antigravity tool completions. Batch boundaries and operation order also make a second calculation diverge.
- The browser computes clock skew once from `server_now` in the page response and treats "now" as `local_clock + skew` thereafter. Read `server_now` from the gateway clock immediately before returning the response. I9 bounds the difference between that clock and the host clock used for block times. The frontend clamps durations to zero or greater.

## 3. Wire Contract (New Fields)

| Shape | Additions | Notes |
|---|---|---|
| Live blocks: SSE `TimelineDraft`, snapshot `ActiveDraftBlock` | `started_at` (required), `ended_at` (`null` while in progress) | The frame where `done` becomes `true` must carry `ended_at` |
| Persistent events: `agent_runtime_events` rows, `RuntimeEventV2` envelope | `started_at`, `ended_at` (required on the normal path; both null for historical and recovered rows whose timing is unknown) | Instantaneous events (`turn_opened`, `turn_ended`, `input`, `harness_switch`, etc.) have `started_at == ended_at` |
| Page response `TimelinePage` | `server_now`, `active_turn_started_at` (`null` when no turn is active) | |

**Block start-time rule (single rule)**: `started_at` is the instant when the work began.
- Model-produced blocks (`reasoning`, `reply`, `tool_call`): start when the model resumes work, i.e., the `ended_at` of the immediately preceding event in the same turn. `turn_opened`, `input`, and visible `reply` all count as a "preceding event", so the first block of a turn naturally starts at `turn_opened` without a special case.
- Tool outputs (`tool_result`): start when the corresponding tool call was emitted (that `tool_call`'s `ended_at`).
- A block ends when the host observes its completion. The `turn_ended` event marks the end of the turn and leaves block timestamps unchanged.
- Blocks within a turn have no gaps between them.
- **Persisted rows** carry the host's observation for the same block, independent of recovery batch size or the order of recovery and turn cleanup. When the host has no observation, apply the same rule to the session file and constrain the result to the interval from `turn_opened` to `turn_ended`. Leave timestamps null when the evidence is insufficient. Every path uses observed or derivable timestamps and avoids placeholders such as 1970.

**Block identity.** Live blocks and settled rows share `(turn_id, kind, block_id)`. Native uses message and block positions; Claude Code uses message ID with block index or `tool_use_id`; Codex uses item ID; Antigravity uses the record position and call ordinal resolved by its existing projection. Persistence uses this identity to look up observations and avoids matching by text or row order. The host keeps observations in bounded process memory and releases them after a successful commit. When the bound is reached, the oldest observations are evicted with a warning and those rows use file recovery. Report observed, matched, file-derived, and unmatched block counts as events for each harness. Warn on unmatched blocks on the normal path.

**Persist completed blocks independently.** Settle each available row when its block completes, even while other blocks are open. If its turn cannot be resolved exactly, use the prior known turn at that point in the record and log a warning. Timing and attribution failures must allow visible replies to persist and be delivered.

**Unknown timestamps.** Paired null columns represent unknown timing. A check accepts either two null timestamps or two ordered timestamps. The migration does not rewrite the table. Types, I1 tests, and production counts of newly written null times enforce timing on the normal path. Recovery still persists and delivers a row when timing is unknown. A one-time idempotent backfill derives times for historical rows with sufficient evidence and reports unknown rows grouped by agent, date, and reason. The frontend computes item and block timers from timed items and omits timers without any timed item.

Removals: delete the `phase_changed` event kind and `phase` field (zero writers across the repo; unused by the frontend). Body duration fields that become unread (`reasoning_ms`, `exec_ms`, `code_elapsed_ms`, `model_call_ms`, etc.) are deleted in the same PR that updates the last reader, leaving no compatibility tail.

## 4. Turn Boundaries: Single Writer

- **The host driving the turn is the sole writer.** It writes `turn_opened` when submitting input to the model. It writes `turn_ended` immediately on completion, failure, or interruption, before the next turn and while the driver is still running. A separate change implements these boundary rules through the reader definition below. Harness switching follows in a separate PR.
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
- `turn_opened` and `turn_ended` are timing markers. They contribute to the block duration without rendering as rows. The first block starts at `turn_opened`, and a turn that ends without a visible reply ends its block at `turn_ended`. A block containing only markers is hidden.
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
| I1 | Every live block and every event persisted on the normal path has `started_at`; `ended_at >= started_at`; within a turn, `ended_at` never moves backwards; the identities of live blocks and settled rows match one to one | Backend contract tests (Native, Claude Code, Codex, Antigravity) and production counts of untimed rows and unmatched blocks |
| I2 | On the normal path, the live and persisted timestamps of each block are identical across recovery batch sizes, recovery and cleanup order, and number of turns. On the recovery path, timestamps stay within the turn interval and never move backwards | Property tests comparing each block of a scripted session across randomized batch sizes and execution order (Native, Claude Code, Codex, Antigravity) |
| I3 | Working / Worked timers never move backwards, reset to zero, or render without a duration across reload, agent switch, SSE reconnect, block completion, continued work after a visible reply, and turn end | End-to-end test recording every rendered header value across the full scenario (not sampling a few points). Pages and SSE frames are generated by backend code (scripted turn through real block tracking and page serialization), with CI checking fixture freshness against code |
| I4 | An agent not in `running` status has no active turn | API tests + production scheduled check |
| I5 | Every `turn_opened` eventually has a `turn_ended` with the same `turn_id` | Backend tests (including harness switch and crash recovery) + production scheduled check |
| I6 | Any turn containing a user-visible reply has a delivery receipt within 60 seconds of turn end | Production scheduled check |
| I7 | After switching harnesses in any order, the event stream epoch matches the current epoch and the next turn persists normally | Backend tests (`A->B`, `A->B->A`, switch after activation failure) + production scheduled check |
| I8 | Live-stream convergence: under arbitrary frame drops, duplicates, reordering, and stale snapshots, once the stream stops the frontend state equals the server's final state; continuous streaming bounds page-refetch request count | Frontend property tests against the real pool and store |
| I9 | Each host clock differs from the gateway clock by less than 1 second | Production scheduled check |

## 9. Phasing

- **Phase 1** (Sections 2-8 of this specification): server-side timestamps in protocol, single writer for turn boundaries, pure-projection frontend, executable invariant checks.
- **Phase 2**: persist completed external-harness blocks from the host mid-turn; demote record recovery to crash catch-up; delete V1 (`ReadTimelineSink` V1 branch, legacy frontend store, `timeline_snapshot`); simplify snapshot size caps and eviction rules.

Section 6 superseded in part (start and end of a work block) by: [The work timer counts from the submitted message](frontend/ui/2026-12-24-work-timer-from-submission.md)
