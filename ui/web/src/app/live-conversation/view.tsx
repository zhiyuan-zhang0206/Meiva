"use client";

import { USER_SEND_OPERATION_PREFIX } from "@/lib/contracts/constants-generated";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useState } from "react";

import { errMsg } from "@/lib/contracts/errors";
import { isHostQuote, type AnswerQuestions, type ChatQuote, type QuestionDisplay } from "@/lib/contracts/types";
import { FLEX } from "@/lib/layout/layout";
import { CONVERSATION_RETENTION_MS } from "@/lib/layout/switch-budget";
import { useStore } from "@/lib/state/store";
import type { LiveChatClient, LiveChatFrame } from "@/lib/transport/host/live";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";
import { ApiError } from "@/lib/transport/api";
import { questionBatchIntent, useWallNow, type QuestionSubmitFeedback } from "@/lib/transport/transport-context";

import { orderedTimelineItems } from "./timeline/timeline";
import {
  applyLiveFrame,
  prependOlder,
  reconcileTail,
  retainTimeline,
  timelineQueryKey,
  type CachedTimeline,
} from "./timeline/timeline-cache";
import {
  hasActiveItem,
  latestSuggestions,
  pendingUserMessages,
  tailSeq,
  toBackendTimelineItem,
} from "./timeline/timeline-view-model";
import { useLiveStream } from "./use-live-stream";

const PAGE_LIMIT = 128;

export function useLiveConversation(
  row: LiveChatAgent | undefined,
  client: LiveChatClient,
  refreshRoster: () => void = () => undefined,
) {
  const wallNow = useWallNow();
  const queryClient = useQueryClient();
  const [sendErrors, setSendErrors] = useState<ReadonlyMap<string, string>>(() => new Map());
  const [olderRequest, setOlderRequest] = useState<{ scope: string; cursor: string; reader: boolean }>();
  const [inFlightQuestions, setInFlightQuestions] = useState<ReadonlyMap<string, readonly number[]>>(() => new Map());
  const [questionFeedbacks, setQuestionFeedbacks] = useState<ReadonlyMap<string, QuestionSubmitFeedback>>(() => new Map());

  const agent = row?.agent;
  const scope = row ? `${row.node}:${row.agent}:${row.harness}:${row.alias ?? ""}` : undefined;
  const canSend = row?.capabilities.submit === true;
  const sendError = agent === undefined ? undefined : sendErrors.get(agent);

  const timelineKey = useMemo(() => timelineQueryKey(scope), [scope]);
  const timeline = useQuery({
    queryKey: timelineKey,
    enabled: row !== undefined,
    staleTime: 0,
    gcTime: CONVERSATION_RETENTION_MS,
    retry: false,
    // The reducers already keep unchanged rows, and the row Map, by reference.
    structuralSharing: false,
    queryFn: async ({ signal }) => {
      if (!row) throw new Error("Missing agent.");
      const atRequest = queryClient.getQueryData<CachedTimeline>(timelineKey);
      const page = await client.timeline(row, { limit: PAGE_LIMIT }, signal);
      const serverMs = Date.parse(page.server_now);
      // Read the cache again: stream frames may have landed while the page was in flight.
      return reconcileTail(
        queryClient.getQueryData<CachedTimeline>(timelineKey),
        atRequest,
        page,
        Number.isFinite(serverMs) ? serverMs - wallNow() : undefined,
      );
    },
  });
  const cached = row ? timeline.data : undefined;
  const loadFailed = row !== undefined && timeline.isError;
  const nextBeforeSeq = cached?.nextBeforeSeq ?? null;
  const activeTurnId = cached?.activeTurnId ?? null;
  const working = cached?.working ?? false;
  // Derived from the cursor, so the older rows and the end of the read land in the same render.
  const loadingOlder = olderRequest !== undefined && olderRequest.scope === scope && olderRequest.cursor === nextBeforeSeq;

  useEffect(() => {
    if (scope !== undefined) retainTimeline(queryClient, scope);
  }, [queryClient, scope]);

  const reloadSnapshot = useCallback(() => {
    void queryClient.refetchQueries({ queryKey: timelineKey, exact: true });
  }, [queryClient, timelineKey]);

  // A stream resumed from a retained revision can be told to resync, on every reconnect, while the
  // tail is already being read. Joining that read lets it finish.
  const resyncSnapshot = useCallback(() => {
    void queryClient.refetchQueries({ queryKey: timelineKey, exact: true }, { cancelRefetch: false });
  }, [queryClient, timelineKey]);

  const handleFrame = useCallback((frame: LiveChatFrame) => {
    if (frame.type !== "item_upsert" && frame.type !== "item_delta") return;
    queryClient.setQueryData<CachedTimeline>(timelineKey, (current) => current && applyLiveFrame(current, frame));
    if (frame.type === "item_upsert") refreshRoster();
  }, [queryClient, refreshRoster, timelineKey]);

  useLiveStream(
    cached ? row : undefined,
    client,
    cached?.headRev,
    handleFrame,
    resyncSnapshot,
  );

  const questionsKey = useMemo(() => ["live-questions", scope] as const, [scope]);
  const stepsKey = useMemo(() => ["live-steps", scope] as const, [scope]);
  const questions = useQuery({
    queryKey: questionsKey,
    enabled: row !== undefined,
    staleTime: 0,
    retry: false,
    queryFn: ({ signal }) => row ? client.questions(row, signal) : Promise.reject(new Error("Missing agent.")),
  });
  const stepsQuery = useQuery({
    queryKey: stepsKey,
    enabled: row !== undefined,
    staleTime: 0,
    retry: false,
    queryFn: ({ signal }) => row ? client.steps(row, signal) : Promise.reject(new Error("Missing agent.")),
  });
  const refreshQuestions = useCallback(async () => {
    await queryClient.refetchQueries({ queryKey: questionsKey, exact: true }, { cancelRefetch: false });
  }, [queryClient, questionsKey]);
  const applyQuestions = useCallback((open: QuestionDisplay[]) => {
    queryClient.setQueryData<QuestionDisplay[]>(questionsKey, open);
  }, [queryClient, questionsKey]);
  const inFlightQuestionIds = useMemo(
    () => (scope ? inFlightQuestions.get(scope) : undefined),
    [inFlightQuestions, scope],
  );
  const questionFeedback = useMemo(
    () => (scope ? questionFeedbacks.get(scope) : undefined),
    [questionFeedbacks, scope],
  );
  const pendingQuestions = useMemo(() => {
    const rows = questions.data ?? [];
    if (!inFlightQuestionIds?.length) return rows;
    const hidden = new Set(inFlightQuestionIds);
    return rows.filter((q) => !hidden.has(q.id));
  }, [inFlightQuestionIds, questions.data]);
  const answerQuestions = useCallback(async (body: AnswerQuestions, operationKey: string) => {
    if (!row || !scope) throw new Error("Missing live Chat grant.");
    const targetRow = row;
    const targetScope = scope;
    const targetKey = questionsKey;
    const submittedIds = body.expected_ids;
    const submittedSet = new Set(submittedIds);
    const intent = questionBatchIntent(targetRow.agent, body);
    const previous = queryClient.getQueryData<QuestionDisplay[]>(targetKey);

    setInFlightQuestions((prev) => {
      const next = new Map(prev);
      const merged = new Set([...(prev.get(targetScope) ?? []), ...submittedIds]);
      next.set(targetScope, [...merged]);
      return next;
    });
    setQuestionFeedbacks((prev) => {
      if (!prev.has(targetScope)) return prev;
      const next = new Map(prev);
      next.delete(targetScope);
      return next;
    });
    queryClient.setQueryData<QuestionDisplay[]>(targetKey, (current) =>
      (current ?? []).filter((q) => !submittedSet.has(q.id)),
    );
    void queryClient.cancelQueries({ queryKey: targetKey, exact: true });

    const clearInFlight = () => {
      setInFlightQuestions((prev) => {
        const current = prev.get(targetScope);
        if (!current) return prev;
        const remaining = current.filter((id) => !submittedSet.has(id));
        const next = new Map(prev);
        if (remaining.length > 0) next.set(targetScope, remaining);
        else next.delete(targetScope);
        return next;
      });
    };

    try {
      const result = await client.answerQuestions(targetRow, body, operationKey);
      clearInFlight();
      if (result.kind === "changed") {
        queryClient.setQueryData<QuestionDisplay[]>(targetKey, result.open);
        setQuestionFeedbacks((prev) => {
          const next = new Map(prev);
          next.set(targetScope, { changed: true, error: null });
          return next;
        });
        return result;
      }
      useStore.getState().clearQuestionDrafts(targetRow.agent, submittedIds);
      return result;
    } catch (error: unknown) {
      clearInFlight();
      queryClient.setQueryData<QuestionDisplay[]>(targetKey, (current) => {
        if (!previous) return current ?? [];
        const byId = new Map<number, QuestionDisplay>((current ?? []).map((q) => [q.id, q]));
        for (const q of previous) {
          if (!byId.has(q.id)) byId.set(q.id, q);
        }
        return [...byId.values()].sort((a, b) => a.id - b.id);
      });
      setQuestionFeedbacks((prev) => {
        const next = new Map(prev);
        next.set(targetScope, {
          changed: false,
          error: `Submit failed: ${errMsg(error)}`,
          retry: { intent, key: operationKey },
        });
        return next;
      });
      throw error;
    }
  }, [client, queryClient, questionsKey, row, scope]);

  const stop = useMutation({
    mutationFn: ({ grant, turnId }: { grant: LiveChatAgent; turnId: string }) => client.stop(grant, turnId),
    onSuccess: () => {
      reloadSnapshot();
      refreshRoster();
    },
  });

  const itemsById = cached?.itemsById;
  const ordered = useMemo(() => (itemsById ? orderedTimelineItems(itemsById) : []), [itemsById]);
  const items = useMemo(
    () => (row ? ordered.map((local) => toBackendTimelineItem(local, row.agent)) : []),
    [ordered, row],
  );
  const pendingMessages = useMemo(
    () => (row ? pendingUserMessages(ordered, row.agent) : []),
    [ordered, row],
  );
  const suggestions = useMemo(() => latestSuggestions(ordered), [ordered]);
  const observedTailSeq = useMemo(() => tailSeq(ordered), [ordered]);
  const available = cached !== undefined && !loadFailed;
  const hasActive = available && (working || activeTurnId !== null || hasActiveItem(ordered));
  const canStop = available && row?.capabilities.stop === true && activeTurnId !== null;
  const stopUnconfirmed = stop.isError && stop.variables.grant.agent === agent;

  function setSendError(targetAgent: string, error?: string) {
    setSendErrors((current) => {
      if (current.get(targetAgent) === error) return current;
      const next = new Map(current);
      if (error === undefined) next.delete(targetAgent);
      else next.set(targetAgent, error);
      return next;
    });
  }

  async function submit(content: string, files: string[], clientMessageId: string, quote?: ChatQuote) {
    if (!row || !canSend || (files.length > 0 && row.capabilities.attachments !== true) ||
        (quote !== undefined && (!isHostQuote(quote) || quote.source_agent_id !== row.agent))) return false;
    const reference = quote && isHostQuote(quote) ? {
      source_item_id: quote.source_item_id, text: quote.text, role: quote.source_role,
    } : undefined;
    try {
      const send = client.prepareSubmit(row);
      await send(USER_SEND_OPERATION_PREFIX + clientMessageId, content, reference, files, "steer");
    } catch (error: unknown) {
      const detail = error instanceof ApiError ? ` ${error.message}` : "";
      setSendError(row.agent, `Could not confirm the send.${detail} You can edit the draft or try again.`);
      return false;
    }
    setSendError(row.agent);
    reloadSnapshot();
    refreshRoster();
    return true;
  }

  const loadOlder = useCallback((reader: boolean) => {
    if (!row || !scope || !nextBeforeSeq || loadingOlder) return;
    const request = { scope, cursor: nextBeforeSeq, reader };
    setOlderRequest(request);
    void client.timeline(row, { beforeSeq: request.cursor, limit: PAGE_LIMIT }, new AbortController().signal).then(
      (page) => {
        queryClient.setQueryData<CachedTimeline>(timelineKey, (current) => current && prependOlder(current, request.cursor, page));
      },
      () => {
        setOlderRequest((current) => (current === request ? undefined : current));
      },
    );
  }, [client, loadingOlder, nextBeforeSeq, queryClient, row, scope, timelineKey]);

  const activeStartedAt = useMemo(() => {
    for (let i = ordered.length - 1; i >= 0; i -= 1) {
      const item = ordered[i].item;
      if (item.status === "streaming" || item.status === "pending") {
        return item.started_at ?? item.created_at ?? null;
      }
    }
    return null;
  }, [ordered]);

  return {
    items,
    suggestions,
    hasActiveWork: hasActive,
    attachedRunning: available && working,
    activeTurnStartedAt: activeStartedAt,
    serverClockOffsetMs: cached?.serverClockOffsetMs,
    pendingMessages,
    canSend,
    canStop,
    available,
    observedTailSeq,
    loading: row !== undefined && cached === undefined && !loadFailed,
    // Retained rows are on screen while the tail is read again.
    revalidating: cached !== undefined && timeline.isFetching,
    hasMoreOlder: nextBeforeSeq !== null,
    loadingOlder,
    readerLoadingOlder: loadingOlder && olderRequest.reader,
    loadOlder,
    submit,
    pendingQuestions,
    questionsFailed: questions.isError,
    questionFeedback,
    inFlightQuestionIds,
    answerQuestions,
    applyQuestions,
    refreshQuestions,
    steps: stepsQuery.isError ? undefined : stepsQuery.data,
    stop: () => {
      if (row && activeTurnId !== null && canStop) stop.mutate({ grant: row, turnId: activeTurnId });
    },
    status: (
      <>
        {loadFailed && <p role="alert" className="px-4 pt-2 text-sm text-destructive">The conversation is unavailable.</p>}
        {stepsQuery.isError && <p role="alert" className="px-4 pt-2 text-sm text-destructive">Agent steps are unavailable.</p>}
        {(sendError !== undefined || stopUnconfirmed) && (
          <div className="px-4 py-1 text-sm text-muted-foreground">
            {stopUnconfirmed && <p role="alert">The stop request could not be confirmed. You can retry it.</p>}
            {sendError !== undefined && agent !== undefined && (
              <div className={`${FLEX} items-start gap-2`}>
                <p role="alert">{sendError}</p>
                <button type="button" className="pointer-events-auto shrink-0 underline" onClick={() => setSendError(agent)}>
                  Dismiss send error
                </button>
              </div>
            )}
          </div>
        )}
      </>
    ),
  };
}
