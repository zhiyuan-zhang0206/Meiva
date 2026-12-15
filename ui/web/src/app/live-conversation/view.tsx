"use client";

import { type InfiniteData, useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { isExternalAgent, isOwnerQuote, type AnswerQuestions, type ChatQuote, type PendingChatMessage, type QuestionDisplay } from "@/lib/contracts/types";
import { INBOX_REJECTED_BEFORE_ADMISSION, type LiveChatClient } from "@/lib/transport/frozen-chat/live";
import type { LiveChatAgent, LiveTimelinePage, LiveTurn } from "@/lib/transport/frozen-chat/live-wire";
import { ApiError, loadPendingSends, type PendingSendIO } from "@/lib/transport/api";
import { useWallNow } from "@/lib/transport/transport-context";

import { completeLiveSend, preserveLiveSend, RetryTextMismatch } from "./send";
import { currentLiveTurn, currentTimelineItems, latestEntrySuggestions, livePendingMessages, ownerFiles } from "./timeline";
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

const MAX_HEAD_CONTINUATION_PAGES = 8;

function needsOlderHeadPage(entries: readonly LiveTurn[], nextBeforeId: number | null): boolean {
  if (nextBeforeId === null || entries.length === 0) return false;
  if (entries.every(({ status }) => status === "received")) return true;
  const loadedIds = new Set(entries.map((entry) => entry.inbox_id));
  if (entries.some((entry) =>
    entry.foreground_inbox_id !== undefined &&
    entry.foreground_inbox_id < nextBeforeId &&
    !loadedIds.has(entry.foreground_inbox_id)
  )) {
    return true;
  }
  return entries.every((entry) =>
    entry.status === "received" ||
    (entry.foreground_inbox_id === undefined &&
      entry.status === "running" &&
      entry.reply === null &&
      (entry.work_items?.length ?? 0) === 0)
  );
}

async function readLivePage(
  client: LiveChatClient, row: LiveChatAgent, before: number | null, signal: AbortSignal, wallNow: () => number,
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
    page.next_before_id !== null &&
    needsOlderHeadPage(entries, page.next_before_id)
  ) {
    const cursor = page.next_before_id;
    const nextPage = await client.timeline(row.agent, cursor, signal, row, "latest");
    entries.push(...nextPage.entries);
    pagesFetched += 1;
    page = nextPage;
    if (page.next_before_id !== null && page.next_before_id >= cursor) break;
  }
  return { page: { ...page, entries }, offsetSample, rttMs };
}

export function useLiveConversation(
  row: LiveChatAgent | undefined,
  client: LiveChatClient,
  journal: PendingSendIO | null,
  unreadCount = row?.unread_count,
  onDisplaysRead?: () => void,
) {
  const t = useTranslations("node");
  const wallNow = useWallNow();
  const queryClient = useQueryClient();
  const [sendIssues, setSendIssues] = useState<ReadonlyMap<string, SendIssue>>(() => new Map());
  const [inFlightSends, setInFlightSends] = useState<ReadonlyMap<string, string>>(new Map());
  const [receipts, setReceipts] = useState<PendingReceipt[]>([]);
  const [readerPull, setReaderPull] = useState(false);
  const agent = row?.agent;
  const pendingSend = useMemo(() => agent === undefined ? null : savedSend(journal, agent), [agent, journal]);
  const sendIssue = agent === undefined ? null : sendIssues.has(agent) ? sendIssues.get(agent) : pendingSend;
  const { node, generation, alias } = row ?? {};
  const key = useMemo(() => ["original-chat", "live-timeline", agent, node, generation, alias] as const,
    [agent, node, generation, alias]);
  const scope = JSON.stringify(key);
  const bestClock = useRef<{ scope: string; rttMs: number; offsetMs: number } | null>(null);
  const olderRead = useRef<{ scope: string; done: Promise<unknown> } | null>(null);
  const readPage = useCallback(async (before: number | null, signal: AbortSignal) => {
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
    queryFn: ({ pageParam, signal }) => readPage(pageParam === 0 ? null : pageParam, signal),
    initialPageParam: 0,
    getNextPageParam: (page) => page.next_before_id,
    retry: false,
  });
  const questionKey = useMemo(() => ["original-chat", "live-questions", agent, node, generation] as const,
    [agent, node, generation]);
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
  const stepsKey = useMemo(() => ["original-chat", "live-steps", agent, node, generation] as const,
    [agent, node, generation]);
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
      retry: false,
    }).catch(() => undefined);
    if (!head) return;
    const loadingOlder = olderRead.current;
    if (loadingOlder?.scope === scope) await loadingOlder.done;
    queryClient.setQueryData<InfiniteData<LiveTimelinePage & { serverClockOffsetMs?: number }>>(key, (current) => {
      if (!current) return current;
      const [previous, ...older] = current.pages;
      const tail = head.entries.at(-1)?.inbox_id;
      const bridge = older.length > 0 && tail !== undefined
        ? previous.entries.filter((entry) => entry.inbox_id < tail)
        : [];
      const first = {
        ...head,
        entries: [...head.entries, ...bridge],
        next_before_id: older.length > 0 ? previous.next_before_id : head.next_before_id,
      };
      return { ...current, pages: [first, ...older] };
    });
  }, [queryClient, key, row, readPage, scope, refreshSteps]);
  const stop = useMutation({
    mutationFn: ({ grant, turn }: { grant: LiveChatAgent; turn: LiveTurn }) => client.stop(grant, turn),
    onSettled: refresh,
    retry: false,
  });

  const scopedData = timeline.data;
  const available = !timeline.isError && scopedData !== undefined;
  const entries = useMemo(() =>
    Array.from(new Map(scopedData?.pages.toReversed().flatMap((page) =>
      page.entries.toReversed().map((entry) => [entry.inbox_id, entry] as const)
    )).values()).sort((left, right) => left.inbox_id - right.inbox_id),
  [scopedData]);
  const settledInboxes = useMemo(() => new Set(entries.flatMap((entry) =>
    (entry.status === "running" || entry.status === "received") && entry.reply === null ? [] : [String(entry.inbox_id)]
  )), [entries]);
  const drafts = useLiveStream(row, client, refresh, settledInboxes, refreshSteps);
  const priorStart = scopedData?.pages.at(-1)?.next_before_prior_id;
  const prior = useInfiniteQuery({
    queryKey: ["original-chat", "prior-timeline", agent, node, generation, alias, priorStart],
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
  const unavailable = t("replyUnavailable");
  const items = useMemo(() => agent === undefined ? [] : currentTimelineItems(scopedData?.pages, entries, unavailable, agent, olderPages),
    [scopedData, entries, agent, unavailable, olderPages]);
  const active = row === undefined ? null : currentLiveTurn(entries, row);
  const target = active !== null && stop.variables?.turn.inbox_id === active.inbox_id &&
    stop.variables.grant.agent === row?.agent && stop.variables.turn.generation === active.generation ? stop : null;
  const requested = active?.cancel_requested === true || target?.data?.cancel_requested === true;
  const canStop = available && row?.capabilities.stop === true && active?.inbox_id_decimal !== undefined &&
    active.cancel_requested === false && !target?.isPending && !target?.isSuccess;
  const canSend = available && row?.capabilities.submit === true && journal !== null &&
    sendIssue !== "sendJournalUnavailable";
  const latest = entries.findLast((entry) => entry.status !== "received");
  const latestTurn = scopedData === undefined ? undefined : latest ? `${latest.inbox_id}:${latest.status}` : null;
  const lastQuestionTurn = useRef<{ scope: string; turn: typeof latestTurn } | null>(null);
  useEffect(() => {
    const previous = lastQuestionTurn.current;
    lastQuestionTurn.current = { scope, turn: latestTurn };
    if (previous?.scope === scope && previous.turn !== undefined &&
      latestTurn !== undefined && previous.turn !== latestTurn) void refreshQuestions();
  }, [latestTurn, refreshQuestions, scope]);
  const observed = new Set(entries.map((entry) => entry.inbox_id));
  const unseenReceipts = receipts.filter(({ scope: target, message }) =>
    target !== scope || !observed.has(message.id));
  if (unseenReceipts.length !== receipts.length) setReceipts(unseenReceipts);
  const inFlightSend = inFlightSends.get(scope);
  const pendingMessages = agent === undefined ? [] : [
    ...livePendingMessages(entries, agent),
    ...unseenReceipts.filter((receipt) => receipt.scope === scope).map(({ message }) => message),
  ].filter((message) => inFlightSend === undefined || message.browser_send_id !== inFlightSend)
    .sort((left, right) => left.id - right.id);
  const needsReview = active === null && latest?.status === "reconciliation_required";
  const stopUnconfirmed = target?.isError === true && !requested;

  async function submit(content: string, files: string[], composerKey: string, quote?: ChatQuote) {
    if (!row || !canSend || (files.length > 0 && row.capabilities.attachments !== true) ||
        (quote !== undefined && (!isOwnerQuote(quote) || quote.source_agent_id !== row.agent))) return false;
    const reference = quote && isOwnerQuote(quote) ? {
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
          files: ownerFiles({ attachments: receipt.attachments, generation: row.generation }, row.agent),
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
  const observedDisplayId = useMemo(() => entries.reduce<number | null>((max, entry) => {
    if (entry.display_id === undefined) return max;
    return max === null || entry.display_id > max ? entry.display_id : max;
  }, null), [entries]);
  const activeInbox = active?.reply === null ? active.inbox_id_decimal : undefined;
  const resumedItems = useMemo(
    () => [...items, ...draftTimelineItems(drafts, activeInbox, active?.work_items?.flatMap((item) =>
      item.kind === "agent_chat" && item.user_facing === true ? [item.payload] : []
    ))],
    [items, drafts, activeInbox, active?.work_items],
  );

  const clearExternalUnreadOnInteract = useCallback(() => {
    if (!row || (!isExternalAgent(row) && row.capabilities.mark_displays_read !== true) ||
        row.capabilities.mark_displays_read === false || (unreadCount ?? 0) <= 0) return;
    void client.markDisplaysRead(row, observedDisplayId ?? undefined)
      .then(() => onDisplaysRead?.())
      .catch(() => undefined);
  }, [client, observedDisplayId, onDisplaysRead, row, unreadCount]);

  return {
    items: resumedItems,
    suggestions,
    observedDisplayId,
    hasActiveWork: active !== null && active.reply === null,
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
    submit: async (content: string, files: string[], composerKey: string, quote?: ChatQuote) => {
      const ok = await submit(content, files, composerKey, quote);
      if (ok) clearExternalUnreadOnInteract();
      return ok;
    },
    pendingQuestions: questions.isFetchedAfterMount ? questions.data ?? [] : [],
    questionsFailed: questions.isError,
    replaceQuestions(open: QuestionDisplay[]) { queryClient.setQueryData(questionKey, open); },
    answerQuestions: async (body: AnswerQuestions, operationKey: string) => {
      if (!row) throw new Error("Missing live Chat grant.");
      const res = await client.answerQuestions(row, body, operationKey);
      if (res.kind === "settled") clearExternalUnreadOnInteract();
      return res;
    },
    refreshQuestions,
    steps: stepsQuery.data ?? undefined,
    stop: () => {
      if (row && active && canStop) stop.mutate({ grant: row, turn: active });
    },
    status: (
      <>
        {timeline.isError && <p role="alert" className="px-4 pt-2 text-sm text-destructive">{t("timelineUnavailable")}</p>}
        {prior.isError && <p role="alert" className="px-4 pt-2 text-sm text-destructive">{t("earlierTimelineUnavailable")}</p>}
        {(needsReview || latest?.reply_unavailable === true || sendIssue != null || stopUnconfirmed) && (
          <div className="px-4 py-1 text-sm text-muted-foreground">
            {needsReview && <p role="alert">{t(latest.cancel_requested ? "stopNeedsReview" : "turnNeedsReview")}</p>}
            {latest?.reply_unavailable && <p>{unavailable}</p>}
            {stopUnconfirmed && <p role="alert">{t("stopUnconfirmed")}</p>}
            {sendIssue && <p role="alert">{t(sendIssue)}</p>}
          </div>
        )}
      </>
    ),
  };
}
