"use client";

import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useCallback, useMemo, useState } from "react";

import { isOwnerQuote, type AnswerQuestions, type ChatQuote, type QuestionDisplay } from "@/lib/contracts/types";
import { liveWorkspaceQueryKey } from "@/lib/context/use-to-user";
import { INBOX_REJECTED_BEFORE_ADMISSION, type LiveChatClient } from "@/lib/transport/frozen-chat/live";
import type { LiveChatAgent, LiveTurn } from "@/lib/transport/frozen-chat/live-wire";
import { ApiError, loadPendingSends, type PendingSendIO } from "@/lib/transport/api";
import { useApi, useWallNow } from "@/lib/transport/transport-context";

import { completeLiveSend, preserveLiveSend, RetryTextMismatch } from "./send";
import { currentLiveTurn, currentTimelineItems } from "./timeline";
import { draftTimelineItems, useLiveStream } from "./use-live-stream";

function savedSend(journal: PendingSendIO | null, agent: string) {
  try { return journal ? (loadPendingSends(journal.storage).has(agent) ? "reenterRetryText" : null) : "sendJournalUnavailable"; }
  catch { return "sendJournalUnavailable"; }
}

type SendIssue = ReturnType<typeof savedSend> | "retryTextMismatch" | "sendUnconfirmed" | "sendRejected";

export function useLiveConversation(row: LiveChatAgent | undefined, client: LiveChatClient, journal: PendingSendIO | null) {
  const t = useTranslations("node");
  const { newOperationKey } = useApi();
  const wallNow = useWallNow();
  const queryClient = useQueryClient();
  const [sendIssues, setSendIssues] = useState<ReadonlyMap<string, SendIssue>>(() => new Map());
  const [readerPull, setReaderPull] = useState(false);
  const agent = row?.agent;
  const pendingSend = useMemo(() => agent === undefined ? null : savedSend(journal, agent), [agent, journal]);
  const sendIssue = agent === undefined ? null : sendIssues.has(agent) ? sendIssues.get(agent) : pendingSend;
  const { node, generation, alias } = row ?? {};
  const key = useMemo(() => ["original-chat", "live-timeline", agent, node, generation, alias] as const,
    [agent, node, generation, alias]);
  const timeline = useInfiniteQuery({
    queryKey: key,
    enabled: row !== undefined,
    queryFn: async ({ pageParam, signal }) => {
      if (!row) throw new Error("Missing live Chat grant.");
      const page = await client.timeline(row.agent, pageParam === 0 ? null : pageParam, signal, row, "latest");
      return {
        ...page,
        serverClockOffsetMs: page.server_now === undefined ? undefined : Date.parse(page.server_now) - wallNow(),
      };
    },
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
  const refresh = useCallback(async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: key }),
      queryClient.invalidateQueries({ queryKey: questionKey }),
      queryClient.invalidateQueries({ queryKey: liveWorkspaceQueryKey(agent, node, generation) }),
    ]);
  }, [queryClient, key, questionKey, agent, node, generation]);
  const stop = useMutation({
    mutationFn: ({ grant, turn }: { grant: LiveChatAgent; turn: LiveTurn }) => client.stop(grant, turn),
    onSettled: refresh,
    retry: false,
  });

  const scopedData = !timeline.isFetchedAfterMount ? undefined : timeline.data;
  const available = timeline.isSuccess && scopedData !== undefined;
  const entries = useMemo(() =>
    scopedData?.pages.toReversed().flatMap((page) => page.entries.toReversed()) ?? [],
  [scopedData]);
  const settledInboxes = useMemo(() => new Set(entries.flatMap((entry) =>
    (entry.status === "running" || entry.status === "received") && entry.reply === null ? [] : [String(entry.inbox_id)]
  )), [entries]);
  const drafts = useLiveStream(row, client, refresh, settledInboxes);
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
  const latest = entries.at(-1);
  const stopNeedsReview = active === null && latest?.status === "reconciliation_required" &&
    latest.cancel_requested === true;
  const stopUnconfirmed = target?.isError === true && !requested;

  async function submit(content: string, files: string[], _composerKey: string, quote?: ChatQuote) {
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
      attempt = await preserveLiveSend(journal, row.agent, retryContent, newOperationKey, reference ? [] : files);
    } catch (error: unknown) {
      setSendIssue(error instanceof RetryTextMismatch ? "retryTextMismatch" : "sendJournalUnavailable");
      return false;
    }
    try { await send(attempt.key, content, reference, files); }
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
    }
    try {
      completeLiveSend(journal, row.agent, attempt.key);
      setSendIssue(null);
    } catch { setSendIssue("sendJournalUnavailable"); }
    void refresh();
    return true;
  }

  return {
    items: [...items, ...draftTimelineItems(drafts, active?.reply === null ? active.inbox_id_decimal : undefined)],
    hasActiveWork: active !== null && active.reply === null,
    activeTurnStartedAt: active?.started_at ?? null,
    serverClockOffsetMs: scopedData?.pages[0]?.serverClockOffsetMs,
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
      if (timeline.hasNextPage) void timeline.fetchNextPage({ cancelRefetch: false });
      else if (priorChanged) void refresh();
      else if (hasOlderPrior) void prior.fetchNextPage({ cancelRefetch: false });
    },
    submit,
    pendingQuestions: questions.isFetchedAfterMount ? questions.data ?? [] : [],
    questionsFailed: questions.isError,
    replaceQuestions(open: QuestionDisplay[]) { queryClient.setQueryData(questionKey, open); },
    answerQuestions(body: AnswerQuestions, operationKey: string) {
      if (!row) throw new Error("Missing live Chat grant.");
      return client.answerQuestions(row, body, operationKey);
    },
    refreshQuestions: refresh,
    stop: () => {
      if (row && active && canStop) stop.mutate({ grant: row, turn: active });
    },
    status: (
      <>
        {timeline.isError && <p role="alert" className="px-4 pt-2 text-sm text-destructive">{t("timelineUnavailable")}</p>}
        {prior.isError && <p role="alert" className="px-4 pt-2 text-sm text-destructive">{t("earlierTimelineUnavailable")}</p>}
        {(stopNeedsReview || latest?.reply_unavailable === true || sendIssue != null || stopUnconfirmed) && (
          <div className="px-4 py-1 text-sm text-muted-foreground">
            {stopNeedsReview && <p role="alert">{t("stopNeedsReview")}</p>}
            {latest?.reply_unavailable && <p>{unavailable}</p>}
            {stopUnconfirmed && <p role="alert">{t("stopUnconfirmed")}</p>}
            {sendIssue && <p role="alert">{t(sendIssue)}</p>}
          </div>
        )}
      </>
    ),
  };
}
