// meiva:note
// R4 layer 1 — the fold's single entry point (an earlier Task, design §5.2).
//
// applyEvent is the ONLY place the global stream's events reconcile into the
// query cache. The owner (EventStreamProvider) feeds every system event here
// and applies the returned outcome; hooks only read their keys.
//
// Lifecycle hints schedule authoritative roster/directory/detail reads.
// Pages and questions invalidate from event hints.
// The owner coalesces reads and guarantees trailing repair across event races.

import { AGENTS_QUERY_KEY, AGENT_DIRECTORY_QUERY_KEY, AGENT_DETAIL_QUERY_KEY, foldAgents } from "./agents";
import type { SystemEvent } from "../contracts/types";
import { foldQuestions, QUESTIONS_QUERY_KEY } from "./questions";
import type { FoldInvalidation, FoldOutcome, FoldWrite } from "./types";
import { NO_FOLD } from "./types";

export const ATTENTION_COUNTS_KEY = ["attention-counts"] as const;

/** Cache families whose snapshots are repaired by the global system stream.
 * Reconnect invalidates only these owners; unrelated server data such as
 * settings, config, and inspector aggregates did not miss global-fold events. */
export const RECONNECT_QUERY_KEYS: readonly (readonly unknown[])[] = [
  AGENTS_QUERY_KEY,
  AGENT_DIRECTORY_QUERY_KEY,
  AGENT_DETAIL_QUERY_KEY,
  ["to-user"],
  ["ongoing"],
  ["user-messages"],
  QUESTIONS_QUERY_KEY,
  ATTENTION_COUNTS_KEY,
];
export { AGENTS_QUERY_KEY, AGENT_DIRECTORY_QUERY_KEY, AGENT_DETAIL_QUERY_KEY } from "./agents";
export { QUESTIONS_QUERY_KEY } from "./questions";
export { isEpochItemId, isSyntheticEpochItemId, parseEpochItemId, type EpochItemId } from "./epoch-id";
export {
  dropLiveOverlays,
  isDisplayOnlyItemId,
  isEphemeralMarkerId,
  isLiveOverlayId,
  sortPreservingEphemeralMarkers,
} from "./overlay-id";
export { resolveStreamingChat } from "./reply-visibility";
export {
  computeServerClockOffsetMs,
  runtimeTimelinePoolConfig,
  projectRuntimeDraftItem,
  RuntimeDraftBook,
  selectLruEvictionVictim,
  selectVisiblePrewarmCandidates,
  type PrewarmRosterAgent,
  type PrewarmRouteHooks,
  type RuntimeTimelinePoolOptions,
  type RuntimeDraftBlock,
  type RuntimeDraftContext,
  type TimelineRouteKind,
} from "./runtime-drafts";
export {
  isEventForThread,
  isReattachedTimelineContext,
  parseItemId,
  parseItemIdParts,
  sortByItemId,
  standingHeadNoteIds,
  type ItemIdParts,
} from "./item-id";

export interface FoldContext {
  /** Current cache value for a key (undefined = never fetched — never seed). */
  getQueryData: (key: readonly unknown[]) => unknown;
  /** Apply a cache write (a folded value). */
  setQueryData: (key: readonly unknown[], value: unknown) => void;
  /** Invalidate a query family (coalescing and trailing repair live in the owner). */
  invalidateQueries: (key: readonly unknown[]) => void;
}

/** Fold one event from the global broadcast into the query cache.
 *  Pure per-domain reducers produce the outcome; only the application through
 *  `ctx` is side-effecting. Returns the outcome (for tests / owners that want
 *  to observe). */
export function applyEvent(ctx: FoldContext, ev: SystemEvent): FoldOutcome {
  const outcome = foldAgainstCache(ctx, ev);
  for (const write of outcome.writes) {
    ctx.setQueryData(write.key, write.value);
  }
  for (const invalidation of outcome.invalidations) {
    ctx.invalidateQueries(invalidation.key);
  }
  return outcome;
}

/** Fold an event against the live cache — the pure dispatch, exported for
 *  tests. Reducers run only for domains whose events can touch them. */
export function foldAgainstCache(
  _ctx: FoldContext,
  ev: SystemEvent,
): FoldOutcome {
  const writes: FoldWrite[] = [];
  const invalidations: FoldInvalidation[] = [];

  invalidations.push(...foldAgents(ev).invalidations);
  if (ev.role === "agent_updated" || ev.role === "question_asked" || ev.role === "question_resolved") {
    invalidations.push({ key: ATTENTION_COUNTS_KEY });
  }

  if (ev.role === "agent_updated") {
    invalidations.push({ key: ["user-messages", ev.agent_id] });
  }

  if (ev.role === "to_user_changed") {
    invalidations.push({ key: ["to-user", ev.agent_id] });
  }
  if (ev.role === "ongoing_changed") {
    invalidations.push({ key: ["ongoing", ev.agent_id] });
  }
  if (ev.role === "workspace_panels_resync") {
    invalidations.push({ key: ["to-user"] }, { key: ["ongoing"] });
  }

  // meiva:note
  // Questions use the owner's bounded coalescing policy.
  invalidations.push(...foldQuestions(ev).invalidations);

  if (writes.length === 0 && invalidations.length === 0) return NO_FOLD;
  return { writes, invalidations };
}

export type { FoldOutcome };
export { NO_FOLD };
