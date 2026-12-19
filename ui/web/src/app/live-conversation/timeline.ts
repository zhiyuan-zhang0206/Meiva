import type { AgentUuid, BackendTimelineItem, HostQuote, PendingChatMessage } from "@/lib/contracts/types";
import { agentSource } from "@/lib/format/inbound-source";
import type { LiveCliTurn, LiveInboxTurn, LiveTimelinePage, LiveTurn, LiveWorkItem, PriorChatMessage } from "@/lib/transport/host/live-wire";

import { isCliTurn, isInboxTurn } from "./timeline-keys";

/** The entries of the loaded pages, oldest first, each once; the newest page's copy wins. */
export function liveEntries(pages: readonly LiveTimelinePage[]): LiveTurn[] {
  const entries = new Map<string, LiveTurn>();
  for (const page of pages.toReversed()) {
    for (const entry of page.entries.toReversed()) {
      entries.set(entry.timeline_key, entry);
    }
  }
  return Array.from(entries.values());
}

function earlierMessages(terminal: LiveTimelinePage | undefined, pages: readonly LiveTimelinePage[]) {
  const seen = new Set<string>();
  const result: PriorChatMessage[] = [];
  for (const page of [terminal, ...pages]) {
    for (const message of (page?.prior_messages ?? []).toReversed()) {
      if (seen.has(message.id)) continue;
      seen.add(message.id);
      result.push(message);
    }
  }
  return result.reverse();
}

export function currentTimelineItems(
  pages: readonly LiveTimelinePage[] | undefined,
  entries: readonly LiveTurn[],
  unavailable: string,
  agent: AgentUuid,
  olderPages: readonly LiveTimelinePage[] = [],
): BackendTimelineItem[] {
  const prior: BackendTimelineItem[] = earlierMessages(pages?.at(-1), olderPages).map((message) => {
    const id = `host-prior:${agent}:${message.id}`;
    const input = message.role === "user";
    return {
      item_id: id,
      reading_locator: id,
      kind: input ? "inbound_chat" : "agent_chat",
      source: input ? "user" : null,
      payload: message.content,
      created_at: message.created_at,
      show_timestamp: true,
      inbound_id: null,
      runtimeQuoteEligible: true,
      ...(input ? {} : { user_facing: true }),
    };
  });
  return [...prior, ...liveTimelineItems(entries, unavailable, agent)];
}

function pendingOperatorInput(entry: LiveTurn): entry is LiveInboxTurn {
  return isInboxTurn(entry) && entry.status === "received" && entry.input_source === "operator" &&
    entry.delivery !== "queue";
}

function waitingQueued(entry: LiveTurn): boolean {
  return isInboxTurn(entry) && entry.delivery === "queue" && entry.status === "received";
}

function hostQuote(entry: LiveInboxTurn, agent: AgentUuid): HostQuote | undefined {
  if (!entry.quote) return undefined;
  return {
    source_agent_id: agent, source_item_id: entry.quote.source_item_id,
    source_role: entry.quote.role, author: entry.quote.role === "user" ? "User" : "Agent",
    text: entry.quote.text, created_at: null,
  };
}

export function hostFiles(entry: Pick<LiveInboxTurn, "attachments">, agent: AgentUuid) {
  return entry.attachments?.map(({ id, ...file }) => ({
    ...file, url: `host-attachment:${agent}:${id}`,
  }));
}

export function livePendingMessages(entries: readonly LiveTurn[], agent: AgentUuid): PendingChatMessage[] {
  return entries.filter(pendingOperatorInput).map((entry) => ({
    id: entry.inbox_id, source: "user", sender: "user", content: entry.input,
    browser_send_id: entry.browser_send_id, images: null, quote: hostQuote(entry, agent), files: hostFiles(entry, agent),
  }));
}

function isPublicWork(item: LiveWorkItem) {
  return item.kind === "agent_chat" && item.user_facing === true;
}

type HostWorkTurnMeta = NonNullable<BackendTimelineItem["hostWorkTurn"]>;

function parseIsoMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? ms : null;
}

function entryTimeMs(entry: LiveInboxTurn): number | null {
  return parseIsoMs(entry.started_at ?? entry.input_created_at);
}

function workTimeMs(item: LiveWorkItem): number | null {
  return parseIsoMs(item.started_at ?? item.created_at ?? item.ended_at);
}

function liveOrigin(agent: AgentUuid, entry: LiveTurn): string {
  if (entry.timeline_key.startsWith("inbox:")) {
    return `host-live:${agent}:0:${entry.timeline_key.slice("inbox:".length)}`;
  }
  if (entry.timeline_key.startsWith("cli:")) {
    return `host-live:${agent}:0:${entry.timeline_key}`;
  }
  return `host-attached:${agent}:${entry.timeline_key}`;
}

function makeInputItem(
  entry: LiveInboxTurn,
  agent: AgentUuid,
  hostWorkTurn: HostWorkTurnMeta | undefined,
): BackendTimelineItem {
  const origin = liveOrigin(agent, entry);
  const inputTime = entry.input_created_at ?? null;
  return {
    item_id: `${origin}:0`,
    reading_locator: `${origin}:0`,
    kind: "inbound_chat",
    payload: entry.input,
    created_at: inputTime,
    show_timestamp: inputTime !== null,
    source: entry.input_source === "operator" ? "user"
      : agentSource(entry.input_origin ?? null, entry.input_sender_label ?? undefined, entry.input_sender_alias ?? undefined),
    hostWorkTurn,
    inbound_id: entry.inbox_id,
    browser_send_id: entry.browser_send_id,
    runtimeQuoteEligible: true,
    ...(waitingQueued(entry) ? { queued: true } : {}),
    ...(entry.input_source === "operator" && entry.status === "failed" && entry.failure_reason === "not_submitted"
      ? {
        hostSendNotSubmitted: true,
        ...(entry.failure_detail ? { hostSendFailureDetail: entry.failure_detail } : {}),
      } : {}),
    quote: hostQuote(entry, agent),
    files: hostFiles(entry, agent),
  };
}

function makeWorkItem(
  originEntry: LiveInboxTurn,
  agent: AgentUuid,
  item: LiveWorkItem,
  hostWorkTurn: HostWorkTurnMeta | undefined,
): BackendTimelineItem {
  const origin = liveOrigin(agent, originEntry);
  const partial = hostWorkTurn?.active === true && item.activity_pending === true;
  return {
    ...item,
    show_timestamp: item.show_timestamp ?? item.created_at !== undefined,
    user_facing: item.user_facing ?? undefined,
    runtimeQuoteEligible: !partial,
    item_id: `${origin}:work:${item.item_id}`,
    source: item.source ?? null,
    created_at: item.created_at ?? null,
    inbound_id: null,
    hostWorkTurn: isPublicWork(item) ? undefined : hostWorkTurn,
    partial,
  };
}

function makeReplyItem(
  replyEntry: LiveInboxTurn | undefined,
  unavailableEntry: LiveInboxTurn | undefined,
  unavailable: string,
  agent: AgentUuid,
): BackendTimelineItem | null {
  if (replyEntry && replyEntry.reply !== null) {
    const origin = liveOrigin(agent, replyEntry);
    const replyTime = replyEntry.reply_created_at ?? null;
    return {
      item_id: `${origin}:1`,
      reading_locator: `${origin}:1`,
      kind: "agent_chat",
      payload: replyEntry.reply,
      created_at: replyTime,
      show_timestamp: replyTime !== null,
      source: null,
      inbound_id: replyEntry.linked_inbox_id ?? null,
      user_facing: true,
      runtimeQuoteEligible: true,
    };
  }
  if (unavailableEntry) {
    const origin = liveOrigin(agent, unavailableEntry);
    return {
      item_id: `${origin}:1`,
      reading_locator: `${origin}:1`,
      kind: "system_marker",
      payload: `status:${unavailable}`,
      created_at: null,
      show_timestamp: false,
      runtimeQuoteEligible: false,
      source: "system",
      inbound_id: null,
    };
  }
  return null;
}

function renderCliEntry(entry: LiveCliTurn, unavailable: string, agent: AgentUuid): BackendTimelineItem[] {
  const origin = liveOrigin(agent, entry);
  if (entry.reply !== null) {
    return [{
      item_id: `${origin}:1`,
      reading_locator: `${origin}:1`,
      kind: "agent_chat",
      payload: entry.reply,
      created_at: entry.reply_created_at,
      show_timestamp: true,
      source: null,
      inbound_id: null,
      user_facing: true,
      runtimeQuoteEligible: false,
    }];
  }
  if (entry.reply_unavailable === true) {
    return [{
      item_id: `${origin}:1`,
      reading_locator: `${origin}:1`,
      kind: "system_marker",
      payload: `status:${unavailable}`,
      created_at: null,
      show_timestamp: false,
      runtimeQuoteEligible: false,
      source: "system",
      inbound_id: null,
    }];
  }
  return [];
}

interface CohortWorkStep {
  readonly origin: LiveInboxTurn;
  readonly item: LiveWorkItem;
}

function interleaveSecondary(
  workItems: readonly CohortWorkStep[],
  secondaryEntries: readonly LiveInboxTurn[],
  agent: AgentUuid,
  hostWorkTurn: HostWorkTurnMeta | undefined,
  pinFirstSecondary = false,
): BackendTimelineItem[] {
  const result: BackendTimelineItem[] = [];
  let s = 0;
  if (pinFirstSecondary && secondaryEntries.length > 0) {
    result.push(makeInputItem(secondaryEntries[0], agent, hostWorkTurn));
    s = 1;
  }
  let w = 0;
  while (w < workItems.length && s < secondaryEntries.length) {
    const secTime = entryTimeMs(secondaryEntries[s]);
    const wTime = workTimeMs(workItems[w].item);
    if (secTime !== null && (wTime === null || secTime < wTime)) {
      result.push(makeInputItem(secondaryEntries[s++], agent, hostWorkTurn));
    } else {
      const step = workItems[w++];
      result.push(makeWorkItem(step.origin, agent, step.item, hostWorkTurn));
    }
  }
  while (w < workItems.length) {
    const step = workItems[w++];
    result.push(makeWorkItem(step.origin, agent, step.item, hostWorkTurn));
  }
  while (s < secondaryEntries.length) {
    result.push(makeInputItem(secondaryEntries[s++], agent, hostWorkTurn));
  }
  return result;
}

function renderSingleEntry(entry: LiveInboxTurn, unavailable: string, agent: AgentUuid): BackendTimelineItem[] {
  const origin = liveOrigin(agent, entry);
  const hostWorkTurn: HostWorkTurnMeta = {
    id: origin,
    active: entry.status === "running" && entry.reply === null,
    startedAt: entry.started_at ?? null,
    endedAt: entry.ended_at ?? null,
  };
  if (entry.native_items) {
    return entry.native_items.map((item) => ({
      ...item, item_id: `${origin}:${item.item_id}`,
      source: item.source ?? null, created_at: item.created_at ?? null,
      inbound_id: null, runtimeQuoteEligible: false, hostWorkTurn,
    }));
  }
  const displayOnly = entry.entry_kind === "display_to_user" ||
    (entry.input === "" && entry.reply !== null && entry.input_source !== "operator");
  const input = displayOnly ? null : makeInputItem(entry, agent, hostWorkTurn);
  const settled = entry.status === "completed" && entry.reply !== null;
  const work = (entry.work_items ?? [])
    .filter((item) => !settled || !isPublicWork(item))
    .map((item) => makeWorkItem(entry, agent, item, hostWorkTurn));
  const tail = makeReplyItem(
    entry.reply !== null ? entry : undefined,
    entry.reply === null && entry.reply_unavailable ? entry : undefined,
    unavailable,
    agent,
  );
  return [
    ...(input ? [input] : []),
    ...work,
    ...(tail ? [tail] : []),
  ];
}

function renderSteeredCohort(cohort: readonly LiveInboxTurn[], unavailable: string, agent: AgentUuid): BackendTimelineItem[] {
  const cohortRunning = cohort.some((entry) => entry.status === "running" && entry.reply === null);
  const replyEntry = cohort.findLast((entry) => entry.reply !== null);
  const unavailableEntry = replyEntry ? undefined : cohort.findLast((entry) => entry.reply_unavailable === true);
  const cohortSettled = replyEntry?.status === "completed";
  const seenWork = new Set<string>();
  const allWork: CohortWorkStep[] = [];
  for (const entry of cohort) {
    for (const item of entry.work_items ?? []) {
      if (seenWork.has(item.item_id)) continue;
      seenWork.add(item.item_id);
      allWork.push({ origin: entry, item });
    }
  }
  const hasPublicWork = allWork.some(({ item }) => isPublicWork(item));
  const cohortStartedAt = cohort[0].started_at ?? null;
  const cohortEndedAt = cohortRunning
    ? null
    : (cohort.findLast((entry) => entry.ended_at != null)?.ended_at ?? null);
  const tail = cohortSettled && hasPublicWork
    ? null
    : makeReplyItem(replyEntry, unavailableEntry, unavailable, agent);
  const humanIndices = cohort.flatMap((entry, index) => entry.input_source === "operator" ? [index] : []);

  if (humanIndices.length === 0) {
    const hostWorkTurn: HostWorkTurnMeta = {
      id: liveOrigin(agent, cohort[0]),
      active: cohortRunning,
      startedAt: cohortStartedAt,
      endedAt: cohortEndedAt,
    };
    const body = interleaveSecondary(allWork, cohort, agent, hostWorkTurn, true);
    return tail ? [...body, tail] : body;
  }

  interface Bucket {
    readonly humanEntry: LiveInboxTurn | null;
    readonly boundaryMs: number | null;
    readonly secondaryEntries: LiveInboxTurn[];
    readonly workItems: CohortWorkStep[];
  }
  const buckets: Bucket[] = [];
  if (humanIndices[0] > 0) {
    buckets.push({ humanEntry: null, boundaryMs: null, secondaryEntries: [], workItems: [] });
  }
  for (const idx of humanIndices) {
    buckets.push({
      humanEntry: cohort[idx],
      boundaryMs: entryTimeMs(cohort[idx]),
      secondaryEntries: [],
      workItems: [],
    });
  }
  let secBucket = 0;
  for (const entry of cohort) {
    if (entry.input_source === "operator") {
      while (secBucket + 1 < buckets.length && buckets[secBucket].humanEntry !== entry) {
        secBucket += 1;
      }
      continue;
    }
    buckets[secBucket].secondaryEntries.push(entry);
  }
  let lastWorkBucket = 0;
  for (const step of allWork) {
    const wTime = workTimeMs(step.item);
    let targetBucket = lastWorkBucket;
    if (wTime !== null) {
      targetBucket = 0;
      for (let b = buckets.length - 1; b >= 1; b -= 1) {
        const boundary = buckets[b].boundaryMs;
        if (boundary !== null && wTime >= boundary) {
          targetBucket = b;
          break;
        }
      }
      lastWorkBucket = targetBucket;
    }
    buckets[targetBucket].workItems.push(step);
  }

  const items: BackendTimelineItem[] = [];
  let emittedPriorWork = false;
  for (let i = 0; i < buckets.length; i += 1) {
    const bucket = buckets[i];
    const isLast = i === buckets.length - 1;
    const hasSecondary = bucket.secondaryEntries.length > 0 || bucket.workItems.length > 0;
    const anchor = bucket.humanEntry ?? bucket.secondaryEntries[0];
    const firstWork = bucket.workItems.at(0)?.item;
    if (!isLast) {
      const nextHuman = buckets[i + 1].humanEntry;
      const lastWork = bucket.workItems.at(-1)?.item;
      const bucketStart = bucket.humanEntry?.started_at ??
        firstWork?.started_at ??
        firstWork?.created_at ??
        cohortStartedAt;
      const bucketEnd = lastWork?.ended_at ??
        lastWork?.started_at ??
        lastWork?.created_at ??
        nextHuman?.started_at ??
        nextHuman?.input_created_at ??
        null;
      const turnMeta: HostWorkTurnMeta | undefined = hasSecondary
        ? { id: liveOrigin(agent, anchor), active: false, startedAt: bucketStart, endedAt: bucketEnd }
        : undefined;
      if (bucket.humanEntry) items.push(makeInputItem(bucket.humanEntry, agent, turnMeta));
      if (hasSecondary) {
        emittedPriorWork = true;
        items.push(...interleaveSecondary(
          bucket.workItems,
          bucket.secondaryEntries,
          agent,
          turnMeta,
          bucket.humanEntry === null,
        ));
      }
    } else {
      const lastStart = emittedPriorWork
        ? (bucket.humanEntry?.started_at ?? firstWork?.started_at ?? cohortStartedAt)
        : cohortStartedAt;
      const turnMeta: HostWorkTurnMeta = {
        id: liveOrigin(agent, anchor),
        active: cohortRunning,
        startedAt: lastStart,
        endedAt: cohortEndedAt,
      };
      if (bucket.humanEntry) items.push(makeInputItem(bucket.humanEntry, agent, turnMeta));
      items.push(...interleaveSecondary(bucket.workItems, bucket.secondaryEntries, agent, turnMeta));
    }
  }
  if (tail) items.push(tail);
  return items;
}

function resolveCohortRoots(entries: readonly LiveInboxTurn[]): Map<number, number> {
  const roots = new Map<number, number>();
  let active: { id: number; running: boolean; endedMs: number | null } | undefined;
  for (const entry of entries) {
    if (!entry.timeline_key.startsWith("inbox:")) continue;
    let rootId = entry.foreground_inbox_id ?? undefined;
    if (rootId === undefined) {
      const prev = active;
      const hasNoOwnWork = (entry.work_items?.length ?? 0) === 0;
      if (entry.status === "running" && entry.reply === null) {
        if (prev?.running === true && hasNoOwnWork) {
          rootId = prev.id;
        } else {
          active = { id: entry.inbox_id, running: true, endedMs: null };
          rootId = entry.inbox_id;
        }
      } else {
        const startMs = entryTimeMs(entry);
        const endMs = parseIsoMs(entry.ended_at);
        if (
          prev?.endedMs != null
          && hasNoOwnWork
          && entry.reply === null
          && startMs !== null
          && startMs < prev.endedMs
        ) {
          rootId = prev.id;
        } else {
          active = { id: entry.inbox_id, running: false, endedMs: endMs };
          rootId = entry.inbox_id;
        }
      }
    }
    roots.set(entry.inbox_id, rootId);
  }
  return roots;
}

function liveTimelineItems(entries: readonly LiveTurn[], unavailable: string, agent: AgentUuid): BackendTimelineItem[] {
  const visible = entries.filter((entry): boolean => !pendingOperatorInput(entry));
  const inboxEntries = visible.filter(isInboxTurn);
  const roots = resolveCohortRoots(inboxEntries);
  const cohorts = new Map<string, LiveTurn[]>();
  for (const entry of visible) {
    const key = isInboxTurn(entry) && entry.timeline_key.startsWith("inbox:")
      ? `${roots.get(entry.inbox_id) ?? entry.inbox_id}`
      : entry.timeline_key;
    const group = cohorts.get(key);
    if (group) group.push(entry);
    else cohorts.set(key, [entry]);
  }
  const items: BackendTimelineItem[] = [];
  for (const cohort of cohorts.values()) {
    const [first] = cohort;
    if (isCliTurn(first)) {
      items.push(...renderCliEntry(first, unavailable, agent));
      continue;
    }
    const inboxCohort = cohort.filter(isInboxTurn);
    items.push(...(inboxCohort.length === 1
      ? renderSingleEntry(inboxCohort[0], unavailable, agent)
      : renderSteeredCohort(inboxCohort, unavailable, agent)));
  }
  return items;
}

export function latestEntrySuggestions(entries: readonly LiveTurn[]): readonly string[] | undefined {
  const latest = entries.findLast((entry) => isCliTurn(entry) || entry.status !== "received");
  if (!latest || isCliTurn(latest) || latest.reply == null || !latest.suggestions?.length) return undefined;
  return latest.suggestions;
}

export function currentLiveTurn(entries: readonly LiveTurn[]): LiveInboxTurn | null {
  const running = entries.filter(
    (entry): entry is LiveInboxTurn => isInboxTurn(entry) && entry.status === "running",
  );
  if (running.length === 0) return null;
  const roots = resolveCohortRoots(running);
  const cohorts = new Map<number, LiveInboxTurn[]>();
  for (const entry of running) {
    const root = roots.get(entry.inbox_id) ?? entry.inbox_id;
    const group = cohorts.get(root);
    if (group) group.push(entry);
    else cohorts.set(root, [entry]);
  }
  if (cohorts.size !== 1) return null;
  const [group] = cohorts.values();
  return group.find((entry) => roots.get(entry.inbox_id) === entry.inbox_id) ?? group[0];
}
