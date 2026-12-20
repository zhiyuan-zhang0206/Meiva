"use client";

import { BROWSER_SEND_PREFIX, USER_SEND_OPERATION_PREFIX } from "@/lib/contracts/constants-generated";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useMemo, useRef, useState } from "react";

import { isHostQuote, type AnswerQuestions, type ChatQuote, type InboxDelivery, type PendingChatMessage } from "@/lib/contracts/types";
import { INBOX_REJECTED_BEFORE_ADMISSION, type LiveChatClient } from "@/lib/transport/host/live";
import type { LiveChatAgent, LiveTurn } from "@/lib/transport/host/live-wire";
import { ApiError, loadPendingSends, type PendingSendIO } from "@/lib/transport/api";
import { useWallNow } from "@/lib/transport/transport-context";

import { completeLiveSend, preserveLiveSend, RetryTextMismatch } from "./send";
import { currentLiveTurn, currentTimelineItems, hostFiles, latestEntrySuggestions, liveEntries, livePendingMessages } from "./timeline";
import { isInboxTurn } from "./timeline-keys";
import { draftTimelineItems, useLiveStream } from "./use-live-stream";

function savedSend(journal: PendingSendIO | null, agent: string) {
  try { return journal ? (loadPendingSends(journal.storage).has(agent) ? "reenterRetryText" : null) : "sendJournalUnavailable"; }
  catch { return "sendJournalUnavailable"; }
}

interface PendingReceipt {
  scope: string;
  message: PendingChatMessage;
}

type SendIssue = ReturnType<typeof savedSend> | "retryTextMismatch" | "sendUnconfirmed" | "sendRejected";

const SEND_ISSUE_MESSAGES: Record<NonNullable<SendIssue>, string> = {
  reenterRetryText: "Re-enter the original message to retry its existing operation.",
  retryTextMismatch: "The text differs from the message saved for this retry.",
  sendUnconfirmed: "Delivery could not be confirmed. Retry to check the same message.",
  sendRejected: "The node rejected this message before accepting it. Edit it and send again.",
  sendJournalUnavailable: "Retry information could not be saved in this tab.",
};

const MAX_HEAD_CONTINUATION_PAGES = 8;
const INITIAL_TIMELINE_CURSOR: string | null = null;

function needsOlderHeadPage(entries: readonly LiveTurn[], nextCursor: string | null): boolean {
  if (nextCursor === null || nextCursor.startsWith("attached:")) return false;
  const inboxEntries = entries.filter(isInboxTurn);
  if (inboxEntries.length === 0) return true;
  if (inboxEntries.every(({ status }) => status === "received")) return true;
  const loadedIds = new Set(inboxEntries.map((entry) => entry.inbox_id));
  if (inboxEntries.some(({ foreground_inbox_id: root }) =>
    root != null && !loadedIds.has(root)
  )) {
    return true;
  }
  return inboxEntries.every((entry) =>
    entry.status === "received" ||
    (entry.foreground_inbox_id === undefined &&
      entry.status === "running" &&
      entry.reply === null &&
      (entry.work_items?.length ?? 0) === 0)
  );
}

async function readLivePage(
  client: LiveChatClient, row: LiveChatAgent, before: string | null, signal: AbortSignal, wallNow: () => number,
) {
  const t0 = wallNow();
  const firstPage = await client.timeline(row.agent, before, signal, row, "latest");
  const t1 = wallNow();
  const offsetSample = firstPage.server_now === undefined ? undefined : Date.parse(firstPage.server_now) - (t0 + t1) / 2;
  const rttMs = Math.max(0, t1 - t0);
  if (before !== null) return { page: firstPage, offsetSample, rttMs };

  let page = firstPage;
  const entries = [...page.entries];
  let pagesFetched = 1;
  while (
    pagesFetched < MAX_HEAD_CONTINUATION_PAGES &&
    page.next_cursor !== null &&
    needsOlderHeadPage(entries, page.next_cursor)
  ) {
    const cursor = page.next_cursor;
    const nextPage = await client.timeline(row.agent, cursor, signal, row, "latest");
    entries.push(...nextPage.entries);
    pagesFetched += 1;
    page = nextPage;
    if (page.next_cursor !== null && page.next_cursor === cursor) break;
  }
  return { page: { ...page, entries, active_turn_id: firstPage.active_turn_id }, offsetSample, rttMs };
}

export function useLiveConversation(
  row: LiveChatAgent | undefined,
  client: LiveChatClient,
  journal: PendingSendIO | null,
  refreshRoster: () => void = () => undefined,
) {
  const wallNow = useWallNow();
  const queryClient = useQueryClient();
  const [sendIssues, setSendIssues] = useState<ReadonlyMap<string, SendIssue>>(() => new Map());
  const [inFlightSends, setInFlightSends] = useState<ReadonlyMap<string, string>>(new Map());
  const [receipts, setReceipts] = useState<PendingReceipt[]>([]);
  const [readerPull, setReaderPull] = useState(false);
  const agent = row?.agent;
  const pendingSend = useMemo(() => agent === undefined ? null : savedSend(journal, agent), [agent, journal]);
  const sendIssue = agent === undefined ? null : sendIssues.has(agent) ? sendIssues.get(agent) : pendingSend;
  const { node, alias } = row ?? {};
  const key = useMemo(() => ["original-chat", "live-timeline", agent, node, alias] as const,
    [agent, node, alias]);
  const scope = JSON.stringify(key);
  const bestClock = useRef<{ scope: string; rttMs: number; offsetMs: number } | null>(null);
  const olderRead = useRef<{ scope: string; done: Promise<unknown> } | null>(null);
  const readPage = useCallback(async (before: string | null, signal: AbortSignal) => {
    if (!row) throw new Error("Missing live Chat grant.");
    const { page, offsetSample, rttMs } = await readLivePage(client, row, before, signal, wallNow);
    const previous = bestClock.current;
    const best = previous?.scope === scope ? previous : null;
    if (before === null && !signal.aborted && offsetSample !== undefined && Number.isFinite(offsetSample) &&
      (!best || rttMs <= best.rttMs || Math.abs(offsetSample - best.offsetMs) > 5_000)) {
      bestClock.current = { scope, rttMs, offsetMs: offsetSample };
      return { ...page, serverClockOffsetMs: offsetSample };
    }
    return { ...page, serverClockOffsetMs: best?.offsetMs };
  }, [row, client, wallNow, scope]);
  const timeline = useInfiniteQuery({
    queryKey: key,
    enabled: row !== undefined,
    queryFn: ({ pageParam, signal }: { pageParam: string | null; signal: AbortSignal }) =>
      readPage(pageParam, signal),
    initialPageParam: INITIAL_TIMELINE_CURSOR,
    getNextPageParam: (page) => page.next_cursor,
    retry: false,
  });
  const questionKey = useMemo(() => ["original-chat", "live-questions", agent, node] as const,
    [agent, node]);
  const questions = useQuery({
    queryKey: questionKey, enabled: row !== undefined,
    queryFn: ({ signal }) => {
      if (!row) throw new Error("Missing live Chat grant.");
      return client.questions(row, signal);
    },
    retry: false,
  });
  const refreshQuestions = useCallback(async () => {
    await queryClient.invalidateQueries({ queryKey: questionKey, exact: true });
  }, [queryClient, questionKey]);
  const stepsKey = useMemo(() => ["original-chat", "live-steps", agent, node] as const,
    [agent, node]);
  const stepsQuery = useQuery({
    queryKey: stepsKey,
    enabled: row !== undefined,
    queryFn: async ({ signal }) => {
      if (!row) throw new Error("Missing live Chat grant.");
      return (await client.steps(row, signal)) ?? null;
    },
    retry: false,
  });
  const refresh = useCallback(async () => {
    if (!row) return;
    const loadingOlder = olderRead.current;
    if (loadingOlder?.scope === scope) await loadingOlder.done;
    await Promise.all([key, questionKey, stepsKey].map((queryKey) =>
      queryClient.invalidateQueries({ queryKey, exact: true }, { throwOnError: true })));
  }, [queryClient, key, questionKey, stepsKey, row, scope]);
  const refreshAfterAction = useCallback(async () => {
    refreshRoster();
    await refresh().catch(() => undefined);
  }, [refresh, refreshRoster]);
  const stop = useMutation({
    mutationFn: ({ grant, turnId }: { grant: LiveChatAgent; turnId: string }) => client.stop(grant, turnId),
    onSettled: refreshAfterAction,
    retry: false,
  });

  const scopedData = timeline.data;
  const available = !timeline.isError && scopedData !== undefined;
  const entries = useMemo(() => liveEntries(scopedData?.pages ?? []), [scopedData]);
  const drafts = useLiveStream(row, client, refresh, refreshRoster, wallNow);
  const priorStart = scopedData?.pages.at(-1)?.next_before_prior_id;
  const prior = useInfiniteQuery({
    queryKey: ["original-chat", "prior-timeline", agent, node, alias, priorStart],
    enabled: false,
    initialPageParam: priorStart,
    queryFn: ({ pageParam, signal }) => {
      if (!row || pageParam == null) throw new Error("Missing earlier Chat cursor.");
      return client.earlierTimeline(row, pageParam, signal);
    },
    getNextPageParam: (page, _pages, _current, used) => {
      const next = page.next_before_prior_id;
      return next != null && !used.includes(next) ? next : null;
    },
    staleTime: Infinity,
    retry: false,
  });
  const priorChanged = prior.error instanceof ApiError && prior.error.status === 409;
  const olderPages = priorChanged ? undefined : prior.data?.pages;
  const hasOlderPrior = priorStart != null && (prior.data === undefined || priorChanged || prior.hasNextPage);
  const unavailable = "Provider evidence for this reply is currently unavailable.";
  const items = useMemo(() => agent === undefined ? [] : currentTimelineItems(scopedData?.pages, entries, unavailable, agent, olderPages),
    [scopedData, entries, agent, unavailable, olderPages]);
  const active = currentLiveTurn(entries);
  const activeTurnId = scopedData?.pages[0]?.active_turn_id;
  const target = activeTurnId !== undefined && stop.variables?.turnId === activeTurnId &&
    stop.variables.grant.agent === row?.agent ? stop : null;
  const requested = active?.cancel_requested === true || target?.data?.cancel_requested === true;
  const canStop = available && row?.capabilities.stop === true && activeTurnId !== undefined &&
    !requested && !target?.isPending;
  const canSend = available && row?.capabilities.submit === true && journal !== null &&
    sendIssue !== "sendJournalUnavailable";
  const latest = entries.findLast((entry): entry is Extract<LiveTurn, { inbox_id: number }> =>
    isInboxTurn(entry) && entry.status !== "received"
  );
  const observed = new Set(entries.filter(isInboxTurn).map((entry) => entry.inbox_id));
  const unseenReceipts = receipts.filter(({ scope: target, message }) =>
    target !== scope || !observed.has(message.id));
  if (unseenReceipts.length !== receipts.length) setReceipts(unseenReceipts);
  const inFlightSend = inFlightSends.get(scope);
  const pendingMessages = agent === undefined ? [] : [
    ...livePendingMessages(entries, agent),
    ...unseenReceipts.filter((receipt) => receipt.scope === scope).map(({ message }) => message),
  ].filter((message) => inFlightSend === undefined || message.browser_send_id !== inFlightSend)
    .sort((left, right) => left.id - right.id);
  const stopUnconfirmed = target?.isError === true && !requested;

  async function submit(content: string, files: string[], composerKey: string, quote?: ChatQuote, delivery?: InboxDelivery) {
    if (!row || !canSend || (files.length > 0 && row.capabilities.attachments !== true) ||
        (quote !== undefined && (!isHostQuote(quote) || quote.source_agent_id !== row.agent))) return false;
    const reference = quote && isHostQuote(quote) ? {
      source_item_id: quote.source_item_id, text: quote.text, role: quote.source_role,
    } : undefined;
    const setSendIssue = (issue: SendIssue) => setSendIssues((current) => new Map(current).set(row.agent, issue));
    let send: ReturnType<LiveChatClient["prepareSubmit"]>;
    try { send = client.prepareSubmit(row); }
    catch { setSendIssue("sendUnconfirmed"); return false; }
    let attempt: Awaited<ReturnType<typeof preserveLiveSend>>;
    try {
      const retryContent = reference
        ? JSON.stringify(files.length ? [content, reference, files] : [content, reference])
        : content;
      attempt = await preserveLiveSend(journal, row.agent, retryContent, () => composerKey.startsWith(BROWSER_SEND_PREFIX) ? composerKey.slice(BROWSER_SEND_PREFIX.length) : composerKey, reference ? [] : files);
    } catch (error: unknown) {
      setSendIssue(error instanceof RetryTextMismatch ? "retryTextMismatch" : "sendJournalUnavailable");
      return false;
    }
    const browserSendId = BROWSER_SEND_PREFIX + attempt.key.slice(USER_SEND_OPERATION_PREFIX.length);
    setInFlightSends((current) => new Map(current).set(scope, browserSendId));
    try {
      const receipt = await send(attempt.key, content, reference, files, delivery);
      if ("inboxId" in receipt && receipt.inserted) {
        const message: PendingChatMessage = {
          id: receipt.inboxId, content, quote, images: null, source: "user", sender: "user",
          browser_send_id: browserSendId,
          files: hostFiles({ attachments: receipt.attachments }, row.agent),
        };
        setReceipts((current) => [...current, { scope, message }]);
      }
    }
    catch (error: unknown) {
      if (attempt.firstAttempt && error instanceof ApiError &&
          ((error.status === 422 && error.code === INBOX_REJECTED_BEFORE_ADMISSION) ||
           (error.status === 409 && error.code === "quote_unavailable"))) {
        try {
          completeLiveSend(journal, row.agent, attempt.key);
          setSendIssue("sendRejected");
        } catch { setSendIssue("sendJournalUnavailable"); }
      } else {
        setSendIssue("sendUnconfirmed");
        void refreshAfterAction();
      }
      return false;
    } finally {
      setInFlightSends((current) => {
        const next = new Map(current);
        if (next.get(scope) === browserSendId) next.delete(scope);
        return next;
      });
    }
    try {
      completeLiveSend(journal, row.agent, attempt.key);
      setSendIssue(null);
    } catch { setSendIssue("sendJournalUnavailable"); }
    void refreshAfterAction();
    return true;
  }

  const suggestions = useMemo(() => latestEntrySuggestions(entries), [entries]);
  const resumedItems = useMemo(() => [...items, ...draftTimelineItems(drafts, items)], [items, drafts]);

  const runStatus = scopedData?.pages[0]?.attached_run_status;
  const attachedRunning = available && runStatus === "running";
  return {
    items: resumedItems,
    suggestions,
    hasActiveWork: available && (runStatus === undefined ? activeTurnId !== undefined : attachedRunning),
    attachedRunning,
    activeTurnStartedAt: active?.started_at ?? null,
    serverClockOffsetMs: scopedData?.pages[0]?.serverClockOffsetMs,
    pendingMessages,
    canSend, canStop,
    available,
    observedPublication: scopedData?.pages[0]?.entries.reduce<string | null>((latest, turn) => {
      const published = turn.entry_kind === "cli_turn" ? turn.timeline_seq : turn.publication_seq;
      return turn.reply !== null && published && (latest === null || BigInt(published) > BigInt(latest))
        ? published : latest;
    }, null) ?? null,
    loading: timeline.isPending,
    hasMoreOlder: timeline.hasNextPage || hasOlderPrior,
    loadingOlder: timeline.hasNextPage ? timeline.isFetching : prior.isFetching,
    readerLoadingOlder: readerPull && (timeline.isFetchingNextPage || prior.isFetching),
    loadOlder(reader: boolean) {
      setReaderPull(reader);
      if (timeline.hasNextPage) {
        const request = { scope, done: timeline.fetchNextPage({ cancelRefetch: false }) };
        olderRead.current = request;
        void request.done.finally(() => {
          if (olderRead.current === request) olderRead.current = null;
        });
      } else if (priorChanged) void refreshAfterAction();
      else if (hasOlderPrior) void prior.fetchNextPage({ cancelRefetch: false });
    },
    submit,
    pendingQuestions: questions.isFetchedAfterMount ? questions.data ?? [] : [],
    questionsFailed: questions.isError,
    answerQuestions: (body: AnswerQuestions, operationKey: string) => {
      if (!row) throw new Error("Missing live Chat grant.");
      return client.answerQuestions(row, body, operationKey);
    },
    refreshQuestions,
    steps: stepsQuery.data ?? undefined,
    stop: () => {
      if (row && activeTurnId !== undefined && canStop) stop.mutate({ grant: row, turnId: activeTurnId });
    },
    status: (
      <>
        {timeline.isError && <p role="alert" className="px-4 pt-2 text-sm text-destructive">The conversation is unavailable.</p>}
        {prior.isError && <p role="alert" className="px-4 pt-2 text-sm text-destructive">Earlier messages could not be loaded.</p>}
        {(latest?.reply_unavailable === true || sendIssue != null || stopUnconfirmed) && (
          <div className="px-4 py-1 text-sm text-muted-foreground">
            {latest?.reply_unavailable && <p>{unavailable}</p>}
            {stopUnconfirmed && <p role="alert">The stop request could not be confirmed. You can retry it.</p>}
            {sendIssue && <p role="alert">{SEND_ISSUE_MESSAGES[sendIssue]}</p>}
          </div>
        )}
      </>
    ),
  };
}
