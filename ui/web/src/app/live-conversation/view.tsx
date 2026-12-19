"use client";

import { type InfiniteData, useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { isHostQuote, type AnswerQuestions, type ChatQuote, type PendingChatMessage, type QuestionDisplay } from "@/lib/contracts/types";
import { INBOX_REJECTED_BEFORE_ADMISSION, type LiveChatClient } from "@/lib/transport/host/live";
import type { LiveChatAgent, LiveInboxTurn, LiveTimelinePage, LiveTurn } from "@/lib/transport/host/live-wire";
import { ApiError, loadPendingSends, type PendingSendIO } from "@/lib/transport/api";
import { useWallNow } from "@/lib/transport/transport-context";

import { completeLiveSend, preserveLiveSend, RetryTextMismatch } from "./send";
import { currentLiveTurn, currentTimelineItems, hostFiles, latestEntrySuggestions, liveEntries, livePendingMessages } from "./timeline";
import { compareTimelineKeys, isInboxTurn } from "./timeline-keys";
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

function managedCursorBound(cursor: string): number | null {
  if (!cursor.startsWith("seq1:")) return null;
  const [, anchor = "", rank = ""] = cursor.split(":");
  if (!/^(0|[1-9][0-9]*)$/.test(anchor) || (rank !== "0" && rank !== "1")) return null;
  const value = Number(anchor);
  if (!Number.isSafeInteger(value)) return null;
  return rank === "0" ? value : value + 1;
}

function needsOlderHeadPage(entries: readonly LiveTurn[], nextCursor: string | null): boolean {
  if (nextCursor === null || nextCursor.startsWith("attached:")) return false;
  const inboxEntries = entries.filter(isInboxTurn);
  if (inboxEntries.length === 0) return true;
  if (inboxEntries.every(({ status }) => status === "received")) return true;
  const loadedIds = new Set(inboxEntries.map((entry) => entry.inbox_id));
  const bound = managedCursorBound(nextCursor);
  if (bound !== null && inboxEntries.some(({ foreground_inbox_id: root }) =>
    root != null && root < bound && !loadedIds.has(root)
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

function isAttachedTimeline(page: LiveTimelinePage): boolean {
  return page.next_cursor?.startsWith("attached:") === true ||
    page.entries.some((entry) =>
      !entry.timeline_key.startsWith("inbox:") && !entry.timeline_key.startsWith("cli:")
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
  return { page: { ...page, entries }, offsetSample, rttMs };
}

export function useLiveConversation(
  row: LiveChatAgent | undefined,
  client: LiveChatClient,
  journal: PendingSendIO | null,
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
  const refreshSteps = useCallback(async () => {
    await queryClient.invalidateQueries({ queryKey: stepsKey, exact: true }, { cancelRefetch: false });
  }, [queryClient, stepsKey]);
  const refresh = useCallback(async () => {
    if (!row) return;
    void refreshSteps();
    if (!queryClient.getQueryData(key)) {
      await queryClient.invalidateQueries({ queryKey: key, exact: true }, { cancelRefetch: false });
      return;
    }
    const head = await queryClient.query({
      queryKey: [...key, "head"],
      queryFn: ({ signal }) => readPage(null, signal),
      staleTime: 0,
      gcTime: 0,
      retry: (failures, error) => failures < 3 && (!(error instanceof ApiError) || error.retryable),
      retryDelay: (attempt) => 250 * 2 ** attempt,
    }).catch(() => undefined);
    if (!head) {
      queryClient.setQueryData<InfiniteData<LiveTimelinePage>>(key, (current) => {
        if (!current) return current;
        const [previous, ...older] = current.pages;
        if (previous.attached_run_status !== "running") return current;
        return { ...current, pages: [{ ...previous, attached_run_status: "unavailable" }, ...older] };
      });
      return;
    }
    const loadingOlder = olderRead.current;
    if (loadingOlder?.scope === scope) await loadingOlder.done;
    queryClient.setQueryData<InfiniteData<LiveTimelinePage & { serverClockOffsetMs?: number }>>(key, (current) => {
      if (!current) return current;
      const [previous, ...older] = current.pages;
      if (isAttachedTimeline(head) || isAttachedTimeline(previous)) {
        const fresh = new Set(head.entries.map((entry) => entry.timeline_key));
        const overlap = previous.entries.findIndex((entry) => fresh.has(entry.timeline_key));
        if (older.length === 0 || overlap < 0) {
          return { ...current, pages: [head], pageParams: [INITIAL_TIMELINE_CURSOR] };
        }
        return {
          ...current,
          pages: [{ ...head, entries: [...head.entries, ...previous.entries.slice(overlap).filter(
            (entry) => !fresh.has(entry.timeline_key)
          )], next_cursor: previous.next_cursor }, ...older],
        };
      }
      const tail = head.entries.at(-1)?.timeline_key;
      const bridge = older.length > 0 && tail !== undefined
        ? previous.entries.filter((entry) => {
            const order = compareTimelineKeys(entry.timeline_key, tail);
            return order !== null && order < 0;
          })
        : [];
      const first = {
        ...head,
        entries: [...head.entries, ...bridge],
        next_cursor: older.length > 0 ? previous.next_cursor : head.next_cursor,
      };
      return { ...current, pages: [first, ...older] };
    });
  }, [queryClient, key, row, readPage, scope, refreshSteps]);
  const stop = useMutation({
    mutationFn: ({ grant, turn }: { grant: LiveChatAgent; turn: LiveInboxTurn }) => client.stop(grant, turn),
    onSettled: refresh,
    retry: false,
  });

  const scopedData = timeline.data;
  const available = !timeline.isError && scopedData !== undefined;
  const entries = useMemo(() => liveEntries(scopedData?.pages ?? []), [scopedData]);
  const settledInboxes = useMemo(() => new Set(entries.filter(isInboxTurn).flatMap((entry) =>
    (entry.status === "running" || entry.status === "received") && entry.reply === null ? [] : [String(entry.inbox_id)]
  )), [entries]);
  const drafts = useLiveStream(row, client, refresh, settledInboxes, refreshSteps);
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
  const target = active !== null && stop.variables?.turn.inbox_id === active.inbox_id &&
    stop.variables.grant.agent === row?.agent ? stop : null;
  const requested = active?.cancel_requested === true || target?.data?.cancel_requested === true;
  const canStop = available && row?.capabilities.stop === true && active?.inbox_id_decimal !== undefined &&
    active.cancel_requested === false && !target?.isPending && !target?.isSuccess;
  const canSend = available && row?.capabilities.submit === true && journal !== null &&
    sendIssue !== "sendJournalUnavailable";
  const latest = entries.findLast((entry): entry is Extract<LiveTurn, { inbox_id: number }> =>
    isInboxTurn(entry) && entry.status !== "received"
  );
  const latestTurn = scopedData === undefined ? undefined : latest ? `${latest.inbox_id}:${latest.status}` : null;
  const lastQuestionTurn = useRef<{ scope: string; turn: typeof latestTurn } | null>(null);
  useEffect(() => {
    const previous = lastQuestionTurn.current;
    lastQuestionTurn.current = { scope, turn: latestTurn };
    if (previous?.scope === scope && previous.turn !== undefined &&
      latestTurn !== undefined && previous.turn !== latestTurn) void refreshQuestions();
  }, [latestTurn, refreshQuestions, scope]);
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

  async function submit(content: string, files: string[], composerKey: string, quote?: ChatQuote) {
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
      attempt = await preserveLiveSend(journal, row.agent, retryContent, () => composerKey.replace(/^web-send:/, ""), reference ? [] : files);
    } catch (error: unknown) {
      setSendIssue(error instanceof RetryTextMismatch ? "retryTextMismatch" : "sendJournalUnavailable");
      return false;
    }
    const browserSendId = attempt.key.replace(/^node-send-v2:/, "web-send:");
    setInFlightSends((current) => new Map(current).set(scope, browserSendId));
    try {
      const receipt = await send(attempt.key, content, reference, files);
      if (receipt.inserted) {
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
        void refresh();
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
    void refresh();
    return true;
  }

  const suggestions = useMemo(() => latestEntrySuggestions(entries), [entries]);
  const activeInbox = active?.reply === null ? active.inbox_id_decimal : undefined;
  const resumedItems = useMemo(
    () => [...items, ...draftTimelineItems(drafts, activeInbox, active?.work_items?.flatMap((item) =>
      item.kind === "agent_chat" && item.user_facing === true ? [item.payload] : []
    ))],
    [items, drafts, activeInbox, active?.work_items],
  );

  const runStatus = scopedData?.pages[0]?.attached_run_status;
  const attachedRunning = runStatus === "running";
  return {
    items: resumedItems,
    suggestions,
    hasActiveWork: runStatus === undefined ? active !== null && active.reply === null : attachedRunning,
    attachedRunning,
    activeTurnStartedAt: active?.started_at ?? null,
    serverClockOffsetMs: scopedData?.pages[0]?.serverClockOffsetMs,
    pendingMessages,
    canSend, canStop,
    available,
    observedPublication: scopedData?.pages[0]?.entries.reduce<string | null>((latest, turn) => {
      const published = turn.publication_id_decimal;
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
      } else if (priorChanged) void refresh();
      else if (hasOlderPrior) void prior.fetchNextPage({ cancelRefetch: false });
    },
    submit,
    pendingQuestions: questions.isFetchedAfterMount ? questions.data ?? [] : [],
    questionsFailed: questions.isError,
    replaceQuestions(open: QuestionDisplay[]) { queryClient.setQueryData(questionKey, open); },
    answerQuestions: (body: AnswerQuestions, operationKey: string) => {
      if (!row) throw new Error("Missing live Chat grant.");
      return client.answerQuestions(row, body, operationKey);
    },
    refreshQuestions,
    steps: stepsQuery.data ?? undefined,
    stop: () => {
      if (row && active && canStop) stop.mutate({ grant: row, turn: active });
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
