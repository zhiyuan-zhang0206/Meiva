// R4 layer 1 — timeline-domain fold (Task #1024, design §5.2).
//
// The pure reducer for ONE thread's streaming timeline. Extracted from
// timeline.ts (applySystemEvent + mergeSnapshotWithStreaming + helpers) and
// timeline-store.ts (foldEvent + ThreadTimelineState): the fold lives in
// lib/fold/, while the store owns selected-view lifecycle and notifications.
//
// Input: initial BackendTimelineItem list from GET /timeline (the
// LangGraph state.messages view; the inbound_messages table only
// anchors timestamps); SSE delta events folded in.
// Output: monotonically-appended BackendTimelineItem[]. The frontend
// renders directly, no hidden state.
//
// **Stable id protocol** (2026-05-06): the backend and streaming SSE compute
// `item_id = f"{msg_idx}.{block_idx}"` for current items. Cold-loaded compact
// history uses `s<rank>.<boundary_checkpoint_id>.<msg_idx>.<block_idx>` and
// never participates in the live partial merge. The frontend reducer and
// merge both index by the complete id — so snapshot and
// streaming items align at the same logical position, merge is a direct
// Map<id, item>, no more trail walks + timestamp heuristics (old
// race bugs were rooted in timestamps not distinguishing "new streaming"
// from "commit from the previous reload").
//
// applySystemEvent(items, ev) → handles all SSE events (chat_*/code_*/
//   reasoning_*/exec_*/compact_*/cancelled/error/inbound_arrived/
//   inbound_committed/llm_done). New items are appended at the tail —
//   the single SSE connection (EventSource over TCP) delivers frames in
//   publish order and item_ids are monotonically increasing (msg_idx =
//   len(state.messages) at stream time), so arrival order IS business
//   order in practice. NEW items are still insert-sorted by item_id
//   (sortByItemId — same comparator as mergeSnapshotWithStreaming) rather
//   than blindly tail-appended: creation happens once per item (never per
//   chunk), and a genuinely out-of-order arrival (mid-stream join that
//   missed a *_start, reconnect-window resend) would otherwise sit
//   misplaced until the next snapshot merge. Matched-id deltas update in
//   place. (The pre-2026-05-10 multi-connection architecture that first
//   motivated insert-sort is gone; this is pure defensive consistency.)
//
// mergeSnapshotWithStreaming(prev, snapshot, msg_count, streamingIds) →
//   the incremental-snapshot design (2026-08): each graph node enter the
//   agent publishes a timeline_snapshot carrying ONLY the messages
//   committed since its last snapshot (full-window snapshots happen on
//   process start / after compact / at turn end — the frontend cannot
//   and need not tell them apart). Two rules + one narrow cleanup:
//   (1) item_id in snapshot → replace with the commit version;
//   (2) every prev item NOT in the snapshot is kept — committed items,
//       scroll-loaded history, ephemeral markers (they carry "this
//       happened" info) and the system-prompt item all stay verbatim;
//   (3) narrow stale rule: a prev item still flagged `partial` (an
//       error-interrupted generation never committed) is dropped unless
//       it is the single future position (`msg_idx == msg_count`, still
//       streaming) or still tracked in `streamingIds` (a cancel may drop
//       it by id). Compaction is NOT reconciled here — the store hard-
//       resets on compact_done (see timeline-store.ts).
//
// This module is intentionally self-contained (only ../types): timeline.ts
// re-exports the helpers for its historical importers, so nothing here may
// import ../timeline (cycle).

import { DISPLAY_TO_USER, HIDE_FROM_USER, USER_REPLY_HEADER } from "../contracts/constants-generated";
import type { BackendTimelineItem, ChatStartEvent, SystemEvent } from "../contracts/types";
import { parseItemId } from "./item-id";
import { isLiveOverlayId, sortPreservingEphemeralMarkers } from "./overlay-id";

export { parseItemId, parseItemIdParts, sortByItemId, type ItemIdParts } from "./item-id";

// meiva:link base/agents/messages/reply_intent.py
function stripHeaderSeparator(rest: string): string {
  let idx = 0;
  while (idx < rest.length && (rest[idx] === " " || rest[idx] === "\t")) {
    idx += 1;
  }
  if (idx < rest.length && rest[idx] === "\r") {
    idx += 1;
    if (idx < rest.length && rest[idx] === "\n") {
      idx += 1;
    }
  } else if (idx < rest.length && rest[idx] === "\n") {
    idx += 1;
  }
  return rest.slice(idx);
}

// meiva:link base/agents/messages/reply_intent.py
function stripUserReplyPrefix(text: string): {
  readonly matched: boolean;
  readonly body: string;
} {
  const trimmed = text.trimStart();
  if (!trimmed.startsWith(USER_REPLY_HEADER)) {
    return { matched: false, body: text };
  }
  return { matched: true, body: stripHeaderSeparator(trimmed.slice(USER_REPLY_HEADER.length)) };
}

function resolveStreamingChat(
  rawText: string,
  nonHumanWake: boolean,
  explicitVisibility: boolean,
  mode?: "naive" | "prefix" | "sdk",
): { readonly payload: string; readonly user_facing: boolean } {
  if (mode === "sdk") return { payload: rawText, user_facing: false };
  if (mode === "naive") return { payload: rawText, user_facing: Boolean(rawText.trim()) };
  if (mode === "prefix" || explicitVisibility) {
    const trimmed = rawText.trimStart();
    for (const [marker, visible] of [
      [DISPLAY_TO_USER, true],
      [HIDE_FROM_USER, false],
    ] as const) {
      if (trimmed.startsWith(marker)) {
        const body = stripHeaderSeparator(trimmed.slice(marker.length));
        return body.trim()
          ? { payload: body, user_facing: visible }
          : { payload: "", user_facing: false };
      }
    }
    if (DISPLAY_TO_USER.startsWith(trimmed) || HIDE_FROM_USER.startsWith(trimmed)) {
      return { payload: "", user_facing: false };
    }
    return { payload: rawText, user_facing: false };
  }
  const { matched, body } = stripUserReplyPrefix(rawText);
  if (nonHumanWake) {
    if (matched && body.trim().length > 0) {
      return { payload: body, user_facing: true };
    }
    return { payload: rawText, user_facing: false };
  }
  return { payload: matched ? body : rawText, user_facing: true };
}

/**
 * Stable insert for a NEW item by its numeric item_id — used by the
 * delta-creation paths. Unlike sortByItemId (which moves ephemeral
 * _marker.* items to the end), this only finds the new item's slot among
 * the numeric items and leaves every EXISTING item in place: markers keep
 * their inline position in the flow, and a genuinely out-of-order new id
 * (mid-stream join, reconnect-window resend) still lands in business
 * order. Ephemeral new items append at the tail (their own paths place
 * them).
 */
function insertItemById(items: BackendTimelineItem[], newItem: BackendTimelineItem): BackendTimelineItem[] {
  const parsed = parseItemId(newItem.item_id);
  if (parsed === null) return [...items, newItem];
  let idx = items.length;
  for (let i = 0; i < items.length; i++) {
    const p = parseItemId(items[i].item_id);
    if (p === null) continue; // markers keep their place — never sort past them
    if (p[0] > parsed[0] || (p[0] === parsed[0] && p[1] > parsed[1])) {
      idx = i;
      break;
    }
  }
  return [...items.slice(0, idx), newItem, ...items.slice(idx)];
}

// =============================================================
// SSE event -> items list transformation
// =============================================================

// Find / create an item — indexed by item_id rather than array tail,
// so out-of-order scenarios like chat followed by reasoning_delta
// (Anthropic occasionally interleaves thinking + text) do not misfile
// the delta onto a previous different block.
//
// Matched id → append delta to payload, preserve partial flag (start-
// created items are not partial; delta-only-bootstrap creates with
// partial=true as fallback).
// No matching id → create a new item, insert-sorted by item_id (fixes
// SSE out-of-order arrival bug), partial=true (fallback for users who
// joined mid-stream and missed *_start).
function appendDeltaById(
  items: BackendTimelineItem[],
  itemId: string,
  kind: "agent_chat" | "agent_code" | "agent_reasoning" | "code_output",
  delta: string,
  nowMs = 1,
  chatEvent?: Extract<SystemEvent, { role: "chat_delta" }>,
): BackendTimelineItem[] {
  const idx = items.findIndex((it) => it.item_id === itemId);
  if (idx >= 0) {
    const prev = items[idx];
    if (kind === "agent_chat") {
      const raw = (prev.rawChatPayload ?? prev.payload) + delta;
      const nonHumanWake = Boolean(prev.nonHumanWake ?? chatEvent?.non_human_wake);
      const explicitVisibility = Boolean(prev.explicitVisibility ?? chatEvent?.explicit_visibility);
      const deliveryMode = prev.deliveryMode ?? chatEvent?.delivery_mode ?? undefined;
      const resolved = resolveStreamingChat(raw, nonHumanWake, explicitVisibility, deliveryMode);
      const updated: BackendTimelineItem = {
        ...prev,
        payload: resolved.payload,
        user_facing: resolved.user_facing,
        rawChatPayload: raw,
        nonHumanWake,
        explicitVisibility,
        deliveryMode,
        source_message_id: prev.source_message_id ?? chatEvent?.source_message_id,
      };
      return [...items.slice(0, idx), updated, ...items.slice(idx + 1)];
    }
    const updated: BackendTimelineItem = {
      ...prev,
      payload: prev.payload + delta,
    };
    return [...items.slice(0, idx), updated, ...items.slice(idx + 1)];
  }
  const chatState =
    kind === "agent_chat"
      ? (() => {
          const nonHumanWake = Boolean(chatEvent?.non_human_wake);
          const explicitVisibility = Boolean(chatEvent?.explicit_visibility);
          const deliveryMode = chatEvent?.delivery_mode ?? undefined;
          const resolved = resolveStreamingChat(delta, nonHumanWake, explicitVisibility, deliveryMode);
          return {
            payload: resolved.payload,
            user_facing: resolved.user_facing,
            rawChatPayload: delta,
            nonHumanWake,
            explicitVisibility,
            deliveryMode,
          };
        })()
      : null;
  const newItem: BackendTimelineItem = {
    item_id: itemId,
    kind,
    source: null,
    payload: chatState ? chatState.payload : delta,
    created_at: new Date(nowMs).toISOString(),
    inbound_id: null,
    // Streaming items are never system-note markers, so the flag is unused by
    // their renderers; true keeps the honest "always present" contract.
    show_timestamp: true,
    partial: true,
    ...(chatState
      ? {
          user_facing: chatState.user_facing,
          rawChatPayload: chatState.rawChatPayload,
          nonHumanWake: chatState.nonHumanWake,
          explicitVisibility: chatState.explicitVisibility,
          deliveryMode: chatState.deliveryMode,
          source_message_id: chatEvent?.source_message_id,
        }
      : {}),
    // Start the live "Thinking for Xs" clock the moment the first reasoning
    // fragment lands (used when this delta arrives before its start event).
    ...(kind === "agent_reasoning" ? { reasoningStartedAt: nowMs } : {}),
    // Start the live "writing code for Xs" clock the moment the first code
    // fragment lands (used when this delta arrives before its start event).
    ...(kind === "agent_code" ? { codeStartedAt: nowMs } : {}),
    // Start the live "Running for Xs" clock the moment the first exec output
    // chunk lands.
    ...(kind === "code_output" ? { execPending: true, execStartedAt: nowMs } : {}),
  };
  // Stable insert by item_id: a brand-new id is NOT guaranteed to be the
  // largest — deltas can arrive out of order (mid-stream join that missed
  // *_start, reconnect-window resend), and this pure-delta path never goes
  // through the snapshot merge's re-sort, so a tail append would leave the
  // item misplaced until the next snapshot. insertItemById keeps existing
  // items (including inline markers) exactly where they are.
  return insertItemById(items, newItem);
}

// *_start creates an empty item (no partial flag), insert-sorted by
// item_id. If id already exists (commit version already in items after
// reload, then a *_start arrives — uncommon), no-op, don't recreate.
function createStartItem(
  items: BackendTimelineItem[],
  itemId: string,
  kind: "agent_chat" | "agent_code" | "agent_reasoning",
  nowMs = 1,
  visibility: Pick<ChatStartEvent, "non_human_wake" | "explicit_visibility" | "delivery_mode" | "source_message_id"> = { non_human_wake: false, explicit_visibility: false },
): BackendTimelineItem[] {
  if (items.some((it) => it.item_id === itemId)) return items;
  const { non_human_wake: nonHumanWake, explicit_visibility: explicitVisibility, delivery_mode: deliveryMode } = visibility;
  return insertItemById(items, {
    item_id: itemId,
    kind,
    source: null,
    payload: "",
    created_at: new Date(nowMs).toISOString(),
    inbound_id: null,
    show_timestamp: true,
    ...(kind === "agent_chat"
      ? {
          user_facing: deliveryMode === "naive" || (!deliveryMode && !nonHumanWake && !explicitVisibility),
          rawChatPayload: "",
          deliveryMode: deliveryMode ?? undefined,
          source_message_id: visibility.source_message_id,
          nonHumanWake,
          explicitVisibility,
        }
      : {}),
    // reasoning_start: anchor the live "Thinking for Xs" clock now.
    ...(kind === "agent_reasoning" ? { reasoningStartedAt: nowMs } : {}),
    // code_start: anchor the live "writing code for Xs" clock now.
    ...(kind === "agent_code" ? { codeStartedAt: nowMs } : {}),
  });
}

function upsertItemById(
  items: BackendTimelineItem[],
  next: BackendTimelineItem,
): BackendTimelineItem[] {
  const idx = items.findIndex((it) => it.item_id === next.item_id);
  if (idx >= 0) {
    return [...items.slice(0, idx), next, ...items.slice(idx + 1)];
  }
  // Stable insert by item_id — same out-of-order rationale as
  // appendDeltaById (this path also skips the snapshot merge's re-sort);
  // existing items and markers keep their positions.
  return insertItemById(items, next);
}

/** Freeze live "Thinking for Xs" clocks on all reasoning items — called when
 *  any later block starts (text / code / a new reasoning block) or the turn
 *  ends. The block's elapsed (now − reasoningStartedAt) is stamped into
 *  `reasoningElapsedMs` and the live anchor dropped, so the chip immediately
 *  shows a frozen "Thought for Xs" instead of falling back to a bare
 *  "Thinking" until the snapshot commits the authoritative backend value.
 *  Only touches genuine live clocks (`reasoningStartedAt` set, no committed
 *  `reasoning_ms` yet); committed items keep their backend duration. Each
 *  reasoning block is timed independently — model-agnostic, no assumption
 *  that thinking precedes all text. */
export function freezeReasoningClocks(items: BackendTimelineItem[], nowMs = 1): BackendTimelineItem[] {
  return items.map((it) => {
    if (it.kind === "agent_reasoning" && it.reasoning_ms == null) {
      const startedAt = it.reasoningStartedAt;
      if (startedAt != null && !Number.isNaN(startedAt)) {
        const { reasoningStartedAt: _, ...rest } = it;
        return { ...rest, reasoningElapsedMs: Math.max(nowMs - startedAt, 0) };
      }
    }
    return it;
  });
}

// meiva:note
// Stripping `activity_pending` alongside `codeStartedAt` keeps `hasUnsettledClock`
// false after `settleTurn` runs, so `useTimeline`'s idle-settle effect does not loop
// when an external harness turn ends with an unanswered tool call.
export function clearCodeClocks(items: BackendTimelineItem[], nowMs = 1): BackendTimelineItem[] {
  return items.map((it) => {
    if (it.kind === "agent_code" && it.code_elapsed_ms == null) {
      const startedAt =
        it.codeStartedAt ??
        (it.activity_pending === true && it.created_at ? Date.parse(it.created_at) : undefined);
      if (startedAt != null && !Number.isNaN(startedAt)) {
        const { codeStartedAt: _, activity_pending: __, ...rest } = it;
        return { ...rest, codeElapsedMs: Math.max(nowMs - startedAt, 0) };
      }
      if (it.activity_pending === true) {
        const { activity_pending: _, ...rest } = it;
        return rest;
      }
    }
    return it;
  });
}

export function freezeExecClocks(items: BackendTimelineItem[], nowMs = 1): BackendTimelineItem[] {
  const now = new Date(nowMs).toISOString();
  return items.map((it) => {
    if (it.kind === "code_output" && it.exec_ms == null) {
      const startedAt = it.execStartedAt;
      if (startedAt != null && !Number.isNaN(startedAt)) {
        const { execStartedAt: _, ...rest } = it;
        return { ...rest, created_at: now, execElapsedMs: Math.max(nowMs - startedAt, 0) };
      }
    }
    return it;
  });
}

/** Fold one SystemEvent into the BackendTimelineItem list. Returns a new list (does not mutate the input). */
export function applySystemEvent(
  items: BackendTimelineItem[],
  ev: SystemEvent,
  nowMs = 1,
): BackendTimelineItem[] {
  const now = new Date(nowMs).toISOString();
  if (ev.role === "llm_keepalive") {
    if (items.some((it) => parseItemId(it.item_id)?.[0] === ev.msg_idx)) return items;
    return createStartItem(items, `${ev.msg_idx}.0`, "agent_reasoning", nowMs).map(
      (it) => it.item_id === `${ev.msg_idx}.0` ? { ...it, llmWaiting: true, partial: true } : it,
    );
  }
  let waitingStartedAt: number | undefined;
  if (
    ev.role === "chat_start" || ev.role === "chat_delta" ||
    ev.role === "code_start" || ev.role === "code_delta" ||
    ev.role === "reasoning_start" || ev.role === "reasoning_delta" ||
    ev.role === "exec_start" || ev.role === "exec_output_chunk" ||
    ev.role === "exec_output" || ev.role === "llm_done" ||
    ev.role === "cancelled" || ev.role === "error"
  ) {
    const waitingItem = items.find((it) => it.llmWaiting);
    if (waitingItem) {
      waitingStartedAt = waitingItem.reasoningStartedAt;
      items = items.filter((it) => !it.llmWaiting);
    }
  }
  switch (ev.role) {
    case "chat_start":
      // Chat content begins → reasoning + code phases are over. Freeze the
      // live "Thinking for Xs" clock (stamp its elapsed) and clear the
      // "writing code for Xs" clock from earlier blocks, so their chips show
      // the frozen duration rather than clocks that keep ticking through
      // later phases.
      return freezeReasoningClocks(
        clearCodeClocks(
          createStartItem(
            items, ev.item_id, "agent_chat", nowMs, ev,
          ),
          nowMs,
        ),
        nowMs,
      );
    case "chat_delta":
      return appendDeltaById(
        items, ev.item_id, "agent_chat", ev.content, nowMs, ev,
      );
    case "code_start":
      // Code content begins → reasoning phase is over (same as chat_start),
      // and any previous code block's clock (multi-code turn) is stale.
      // Freeze/clear FIRST, then create the new block, so the new block's own
      // live clock anchor survives — creating first would hand the fresh item
      // to clearCodeClocks, which would immediately strip its codeStartedAt
      // and stamp codeElapsedMs=0 (the bug that kept "Writing code for Xs"
      // from ever appearing during streaming).
      return createStartItem(
        freezeReasoningClocks(clearCodeClocks(items, nowMs), nowMs),
        ev.item_id,
        "agent_code",
        waitingStartedAt ?? nowMs,
      );
    case "code_delta":
      return appendDeltaById(items, ev.item_id, "agent_code", ev.content, waitingStartedAt ?? nowMs);
    case "reasoning_start":
      // A new reasoning block starts → the previous reasoning block (if its
      // clock is still live, e.g. two thinking blocks with no text between)
      // is frozen, and any code-writing clock is cleared. The new block's own
      // live clock is started by createStartItem (added after the freeze, so
      // it keeps its fresh anchor).
      return createStartItem(
        freezeReasoningClocks(clearCodeClocks(items, nowMs), nowMs),
        ev.item_id,
        "agent_reasoning",
        waitingStartedAt ?? nowMs,
      );
    case "reasoning_delta":
      return appendDeltaById(items, ev.item_id, "agent_reasoning", ev.content, waitingStartedAt ?? nowMs);
    case "exec_start":
      // Code stream finished, subprocess began executing — create a
      // code_output placeholder immediately so the output block appears
      // before any chunk arrives. The item_id matches subsequent
      // ExecOutputChunk / ExecOutput events. Clear any codeStartedAt
      // clocks (code writing → execution).
      return upsertItemById(
        freezeReasoningClocks(clearCodeClocks(items, nowMs), nowMs),
        {
          item_id: ev.item_id,
          kind: "code_output",
          source: null,
          payload: "",
          created_at: now,
          inbound_id: null,
          show_timestamp: true,
          execPending: true,
          execStartedAt: nowMs,
        },
      );
    case "exec_output_chunk":
      // A keepalive lets a mid-stream join that missed exec_start create the
      // live output block. Once the block exists, retain the same reference so
      // ~2Hz keepalives do not create re-render churn or append visible text.
      if (ev.keepalive === true) {
        if (items.some((it) => it.item_id === ev.item_id)) return items;
        return appendDeltaById(items, ev.item_id, "code_output", "", nowMs);
      }
      // subprocess stdout/stderr streaming chunks — append to code_output
      // under the same item_id (same behavior as chat/code *_delta).
      // The final ExecOutput same-id upserts and replaces with the
      // commit version that carries an envelope header.
      return appendDeltaById(items, ev.item_id, "code_output", ev.content, nowMs);
    case "exec_output":
      return (() => {
        const existing = items.find((it) => it.item_id === ev.item_id);
        return upsertItemById(items, {
          item_id: ev.item_id,
          kind: "code_output",
          source: null,
          payload: ev.content,
          created_at: now,
          inbound_id: null,
          show_timestamp: true,
          ...(existing?.execStartedAt != null
            ? { execElapsedMs: Math.max(nowMs - existing.execStartedAt, 0) }
            : existing?.execElapsedMs != null
              ? { execElapsedMs: existing.execElapsedMs }
              : {}),
        });
      })();
    case "compact_request":
      // Internal event — compact request notification is not user-visible.
      return items;
    case "compact_done":
      // Internal event — compact completion notification is not user-visible.
      // The timeline reload triggered by useTimeline still fires; only the
      // visible marker is suppressed.
      return items;
    case "compact_started":
    case "compact_finished":
      // Forced-compact live run pair (task #3323) — the ticking "Compacting"
      // block is owned by its own compact_id-keyed consumer; the delta
      // reducer stays a no-op (the pair never becomes a timeline item).
      return items;
    case "error": {
      const blockedError =
        ev.blocked === true &&
        ev.error_class !== null &&
        ev.error_class !== undefined &&
        ev.reason !== null &&
        ev.reason !== undefined &&
        ev.recovery !== null &&
        ev.recovery !== undefined
          ? "Provider permanently rejected the request " +
            `(classification: ${ev.error_class}; reason: ${ev.reason}). ` +
            "The agent is blocked and automated heartbeat retries are stopped. " +
            `Recovery: ${ev.recovery} Details: ${ev.content}`
          : ev.content;
      return [
        ...items,
        {
          item_id: `_marker.${now}`,
          kind: "system_marker",
          source: null,
          payload: `error:${blockedError}`,
          created_at: now,
          inbound_id: null,
          // Rendered by the ephemeral error path, which ignores the flag; true
          // satisfies the always-present contract.
          show_timestamp: true,
        },
      ];
    }
    case "cancelled":
      // Stop button. The in-flight streaming bubble is dropped by the store's
      // processSseEvent, which owns msg_count — the signal for "uncommitted"
      // (a normal streamed bubble has `partial` unset, so it cannot be
      // identified here). The reducer stays a no-op for switch exhaustiveness.
      // Silent — no marker.
      return items;
    // The following cases are all no-ops in the timeline reducer (each
    // consumed by its own independent hook). Merged into a single fall-
    // through block so every case label becomes a type-exhaustive
    // guard. When written apart, adjacent case bodies are identical;
    // removing one would fall through to the next with the same
    // behavior, and mutation testing could not catch a missing case
    // label (split-out bodies are equivalent mutants). Merged, any
    // missing case label fails typechecking at the exhaustive check below.
    /* eslint-disable no-fallthrough */
    case "inbound_arrived":
      // Optimistic update removed — inbound_arrived only triggers
      // turnActive via processSseEvent; no placeholder is inserted in
      // the timeline. Message content is rendered by the snapshot
      // envelope-wrap after inbound_committed → reload.
    case "inbound_committed":
      // reload handled by useTimeline
    case "token_usage":
      // consumed by the useTokenUsage hook, does not enter the timeline
    case "llm_done":
      // reload handled by useTimeline
    case "label_updated":
      // sidebar behavior — useAgentsCacheSync merges into the agents query cache.
    case "to_user_changed":
    case "ongoing_changed":
    case "workspace_panels_resync":
    case "agent_spawned":
    case "agent_updated":
      // sidebar behavior — useAgentsCacheSync merges the snapshot into the
      // agents query cache. processSseEvent early-returns before reaching this
      // reducer, but the case labels stay for switch exhaustiveness.
    case "question_asked":
    case "question_resolved":
      // inbox feed — useInboxFeed invalidate-refetches on these; they never
      // enter the timeline.
    case "notification":
    case "timeline_head":
    case "timeline_draft":
    case "timeline_snapshot":
      // meiva:note
      // Handled before applySystemEvent by store.processSseEvent (mergeSnapshotWithStreaming).
      return items;
    /* eslint-enable no-fallthrough */
  }
  // Archived or version-skewed frames may carry roles this client does not know.
  const _unrecognizedEvent: never = ev;
  return items;
}

/** Merge a server snapshot into the current items (incremental design).
 *
 * Each graph node enter the agent publishes a timeline_snapshot carrying
 * ONLY the messages committed since its last snapshot (`node_log.py`,
 * rendered from in-memory state.messages — race-free, checkpoint commits
 * are async). Full-window snapshots (process start / after compact / turn
 * end) carry the tail window; the frontend cannot and need not tell the
 * shapes apart — both merge by item_id.
 *
 * Rules:
 * 1. item_id in the snapshot → the snapshot's commit version wins
 *    (replaces a streaming partial with the full content, and carries
 *    the committed metadata: reasoning_ms / exec_ms / inbound_id);
 * 2. every prev item NOT in the snapshot is kept verbatim — committed
 *    items, scroll-loaded history, ephemeral markers (they carry "this
 *    happened" info), and 0.0 when an incremental snapshot doesn't carry
 *    it (keeping it by the generic rule avoids re-allocating the ~128KB
 *    object);
 * 3. narrow stale rule: a prev item still flagged `partial` is an
 *    uncommitted generation — normally the single future position
 *    (`msg_idx == msg_count`, LLM/exec still streaming) or tracked in
 *    `streamingIds` (so a cancel can drop it by id). A partial that is
 *    neither (error-interrupted turn, stale after compact) is dropped so
 *    it cannot linger as a ghost bubble.
 *
 * 4. `retires` names overlay ids (`live.*`, an external harness's text while
 *    it is still being written) the snapshot supersedes: they are removed in
 *    the same step the snapshot items land, so the committed row and its
 *    overlay never show together and an overlay never outlives its turn. An
 *    overlay id is otherwise kept like any in-flight partial.
 *
 * Compaction is NOT reconciled here: the store hard-resets the thread on
 * `compact_done` (see timeline-store.ts) because compaction shrinks the
 * history and keep-all would resurrect pre-compact items.
 *
 * Cancel does NOT go through this merge either: the store drops the
 * abandoned generation eagerly by id (streamingIds) on `cancelled`.
 *
 * Fallback path (PR #323 streaming corruption → non-streaming ainvoke):
 * commits the full AIMessage in one shot → the next snapshot contains
 * commit `N.0` → matching by item_id replaces the partial's content.
 */
export function mergeSnapshotWithStreaming(
  prev: BackendTimelineItem[],
  snapshot: readonly BackendTimelineItem[],
  msg_count: number,
  streamingIds: ReadonlySet<string> = new Set(),
  retires: readonly string[] = [],
): BackendTimelineItem[] {
  const committedById = new Map(snapshot.map((it) => [it.item_id, it]));
  const retired = new Set(retires);
  const clientExtras = prev.filter((it) => {
    if (retired.has(it.item_id)) return false;
    const committed = committedById.get(it.item_id);
    if (committed !== undefined) {
      let updated = committed;
      if (
        it.reasoningStartedAt != null &&
        committed.reasoningStartedAt == null &&
        committed.reasoning_ms == null
      ) {
        updated = { ...updated, reasoningStartedAt: it.reasoningStartedAt };
      }
      if (
        it.codeStartedAt != null &&
        committed.codeStartedAt == null &&
        committed.code_elapsed_ms == null
      ) {
        updated = { ...updated, codeStartedAt: it.codeStartedAt };
      }
      if (
        it.execStartedAt != null &&
        committed.execStartedAt == null &&
        committed.exec_ms == null
      ) {
        updated = { ...updated, execStartedAt: it.execStartedAt };
      }
      if (updated !== committed) {
        committedById.set(it.item_id, updated);
      }
      return false;
    }
    const isUncommittedStreamItem =
      Boolean(it.partial) ||
      it.activity_pending === true ||
      (it.reasoningStartedAt != null && it.reasoning_ms == null) ||
      (it.codeStartedAt != null && it.code_elapsed_ms == null) ||
      (it.kind === "code_output" && it.execStartedAt != null && it.exec_ms == null);
    if (!isUncommittedStreamItem) return true;
    // Rule 3: stale partial cleanup — keep only the in-flight ones.
    if (streamingIds.has(it.item_id)) return true;
    const parsed = parseItemId(it.item_id);
    if (parsed === null) return true;
    if (it.kind === "code_output") return parsed[0] <= msg_count;
    if (it.llmWaiting === true) return parsed[0] >= msg_count;
    return parsed[0] === msg_count;
  });
  // Sort committed and streaming items by canonical item_id while keeping
  // ephemeral `_marker.*` items anchored at their original inline position in
  // `prev` instead of floating them past newer messages to the tail.
  const merged = sortPreservingEphemeralMarkers([...committedById.values(), ...clientExtras], prev);
  // Shallow compare: if merged and prev have the same length and matching
  // references at each position, return prev so Zustand setState sees the
  // same reference and short-circuits, skipping a React re-render.
  if (prev.length === merged.length) {
    let same = true;
    for (let i = 0; i < prev.length; i++) {
      if (prev[i] !== merged[i]) {
        same = false;
        break;
      }
    }
    if (same) return prev;
  }
  return merged;
}

// =============================================================
// One thread's fold state + per-thread reducer (from timeline-store)
// =============================================================
/** Selected timeline reducer state. Token values are managed separately by
 * useTokenUsage. No inactive conversation retains this state. */
export interface ThreadTimelineState {
  items: BackendTimelineItem[];
  streamingIds: Set<string>;
  streamingCode: boolean;
  turnActive: boolean;
  turnRunning: boolean;
  arrivedInboundIds: readonly number[];
  hasMoreOlder: boolean;
  /** How many times loadOlder has been called on this thread — drives
   * exponential growth of the older-window fetch limit. Reset to 0 on a
   * cold thread start. */
  olderFetchCount: number;
  /** Compact-reset window flag (per-thread). Set when compact_done arrives
   * for the selected thread: the whole history was rewritten
   * (shrink), keep-all merging would resurrect pre-compact items, and a GET
   * fired during the window may read a lagging pre-compact checkpoint.
   * While set, GET merges are dropped and the first NON-EMPTY
   * timeline_snapshot replaces the items wholesale and clears the flag. */
  resetPending: boolean;
}
const NO_INBOUNDS: readonly number[] = Object.freeze([]);

/** Fold one SSE business event into a SINGLE thread's timeline state — the pure
 *  reducer used for both per-event and batched active-view updates.
 *  `token_usage` / `agent_spawned` / `agent_updated` never reach here — they are
 *  handled by `processSseEvent` before this (token writes the top-level active
 *  token fields only; spawn/update belong to the agents query cache). */
export function foldEvent(t: ThreadTimelineState, ev: SystemEvent, nowMs = 1): ThreadTimelineState {
  // timeline_snapshot: the incremental snapshot the agent publishes on each
  // graph node enter (the gateway forwards it) — only the messages committed
  // since its last snapshot (full-window on process start / after compact /
  // turn end; the two shapes merge identically). msg_count = the FULL
  // len(state.messages); mergeSnapshotWithStreaming distinguishes the still-
  // streaming future partial by msg_idx == msg_count.
  if (ev.role === "timeline_snapshot") {
    const snapItems = ev.items;
    // Full-window snapshots (first publish of a process, compact shrink,
    // claim turn-end fallback) carry the system-prompt item 0.0; incremental
    // ones never do (message 0 is below the cursor). Either way the merge's
    // id-replace rule keeps a single copy — no special-casing needed.
    const snapshotIds = new Set(snapItems.map((it) => it.item_id));
    const retires = ev.retires ?? [];
    const retiredIds = new Set(retires);
    return {
      ...t,
      // Streamed ids now in the snapshot are committed (or retired overlays) →
      // stop tracking them; ids still in flight stay tracked for a later cancel.
      streamingIds: new Set(
        [...t.streamingIds].filter((id) => !snapshotIds.has(id) && !retiredIds.has(id)),
      ),
      items: mergeSnapshotWithStreaming(t.items, snapItems, ev.msg_count, t.streamingIds, retires),
    };
  }

  // cancelled: the kernel discards a cancelled generation (commits nothing), so
  // the still-streaming bubbles are dropped by the exact ids streamed this turn
  // (streamingIds), not a msg_count boundary that could be stale after
  // SSE-missed snapshots. code_output is never in streamingIds, so an
  // interrupted exec's partial output survives; the empty exec placeholder is
  // cleared. Silent: no marker added.
  if (ev.role === "cancelled") {
    return {
      ...t,
      turnActive: false,
      turnRunning: false,
      arrivedInboundIds: NO_INBOUNDS,
      streamingCode: false,
      streamingIds: new Set(),
      items: t.items.filter(
        (it) =>
          !it.llmWaiting &&
          !t.streamingIds.has(it.item_id) &&
          !isLiveOverlayId(it.item_id) &&
          !(it.kind === "code_output" && it.execPending === true && it.payload === ""),
      ),
    };
  }

  // turn lifecycle tracking
  const agentStart =
    ev.role === "llm_keepalive" ||
    ev.role === "chat_start" ||
    ev.role === "code_start" ||
    ev.role === "reasoning_start" ||
    ev.role === "exec_start";
  const turnStart = agentStart || ev.role === "inbound_arrived";
  // streaming flag
  const codeStart = ev.role === "code_start";
  const codeEnd =
    ev.role === "exec_start" ||
    ev.role === "exec_output" ||
    ev.role === "compact_done" ||
    ev.role === "error";

  // Track the ids of agent generation bubbles being streamed this turn (chat /
  // code / reasoning, by start or delta) so a cancel can drop exactly them.
  // exec_output_chunk (code_output) is deliberately not tracked — exec output
  // is not discarded on cancel.
  const isAgentStream =
    ev.role === "chat_start" ||
    ev.role === "chat_delta" ||
    ev.role === "code_start" ||
    ev.role === "code_delta" ||
    ev.role === "reasoning_start" ||
    ev.role === "reasoning_delta";
  const streamingIds = isAgentStream
    ? new Set(t.streamingIds).add(ev.item_id)
    : t.streamingIds;

  // Turn over → freeze any still-live reasoning clock and clear any code-writing
  // clock for items that never got their committed duration, so live clocks stop
  // instead of ticking on dead items. The guard keeps array identity stable when
  // there is no live clock to act on.
  const applied = applySystemEvent(t.items, ev, nowMs);
  const anyLiveClock = applied.some(
    (it) =>
      (it.reasoningStartedAt != null && it.reasoning_ms == null && it.kind === "agent_reasoning") ||
      ((it.codeStartedAt != null || it.activity_pending === true) && it.code_elapsed_ms == null && it.kind === "agent_code") ||
      (it.execStartedAt != null && it.exec_ms == null && it.kind === "code_output"),
  );
  // cancelled is handled above (it flips both flags off); intentionally absent here.
  const hardTurnEnd = ev.role === "llm_done" || ev.role === "error";
  const turnEnd = hardTurnEnd || (ev.role === "exec_output" && !anyLiveClock);
  const items =
    hardTurnEnd && anyLiveClock
      ? freezeExecClocks(clearCodeClocks(freezeReasoningClocks(applied, nowMs), nowMs), nowMs)
      : applied;

  const turnRunning = agentStart ? true : turnEnd ? false : t.turnRunning;
  const arrivedInboundIds =
    agentStart || turnEnd
      ? NO_INBOUNDS
      : ev.role === "inbound_arrived" && !t.turnRunning
        ? [...t.arrivedInboundIds, ev.inbound_id]
        : t.arrivedInboundIds;

  return {
    ...t,
    turnActive: turnStart ? true : turnEnd ? false : t.turnActive,
    turnRunning,
    arrivedInboundIds,
    streamingCode: codeStart ? true : codeEnd ? false : t.streamingCode,
    streamingIds,
    items,
  };
}
