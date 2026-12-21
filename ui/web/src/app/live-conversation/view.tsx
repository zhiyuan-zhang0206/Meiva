"use client";

import { USER_SEND_OPERATION_PREFIX } from "@/lib/contracts/constants-generated";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useState } from "react";

import { errMsg } from "@/lib/contracts/errors";
import { isHostQuote, type AnswerQuestions, type ChatQuote, type QuestionDisplay } from "@/lib/contracts/types";
import { FLEX } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";
import type { LiveChatClient, LiveChatFrame } from "@/lib/transport/host/live";
import type { LiveChatAgent, TimelinePageV4 } from "@/lib/transport/host/live-wire";
import { ApiError } from "@/lib/transport/api";
import { questionBatchIntent, useWallNow, type QuestionSubmitFeedback } from "@/lib/transport/transport-context";

import {
  applyItemDelta,
  applyItemUpsert,
  createTimelineState,
  mergeTimelinePage,
  orderedTimelineItems,
  type TimelineStateMap,
} from "./timeline";
import {
  hasActiveItem,
  latestAssistantSeq,
  latestSuggestions,
  pendingUserMessages,
  toBackendTimelineItem,
} from "./timeline-view-model";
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
  const [itemsById, setItemsById] = useState<TimelineStateMap>(() => createTimelineState());
  const [nextBeforeSeq, setNextBeforeSeq] = useState<string | null>(null);
  const [headRev, setHeadRev] = useState<string | undefined>(undefined);
  const [activeTurnId, setActiveTurnId] = useState<string | null>(null);
  const [working, setWorking] = useState(false);
  const [serverClockOffsetMs, setServerClockOffsetMs] = useState<number | undefined>(undefined);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [readerPull, setReaderPull] = useState(false);
  const [loadedScope, setLoadedScope] = useState<string | undefined>(undefined);
  const [loadFailed, setLoadFailed] = useState(false);
  const [snapshotEpoch, setSnapshotEpoch] = useState(0);
  const [inFlightQuestions, setInFlightQuestions] = useState<ReadonlyMap<string, readonly number[]>>(() => new Map());
  const [questionFeedbacks, setQuestionFeedbacks] = useState<ReadonlyMap<string, QuestionSubmitFeedback>>(() => new Map());

  const agent = row?.agent;
  const scope = row ? `${row.node}:${row.agent}:${row.harness}:${row.alias ?? ""}` : undefined;
  const canSend = row?.capabilities.submit === true;
  const canStop = row?.capabilities.stop === true;
  const sendError = agent === undefined ? undefined : sendErrors.get(agent);

  const applySnapshot = useCallback((page: TimelinePageV4, currentScope: string) => {
    setItemsById(createTimelineState(page.items));
    setNextBeforeSeq(page.next_before_seq ?? null);
    setHeadRev(page.head_rev);
    setActiveTurnId(page.active_turn_id ?? null);
    setWorking(page.working ?? (page.run_status === "running"));
    const serverMs = Date.parse(page.server_now);
    setServerClockOffsetMs(Number.isFinite(serverMs) ? serverMs - wallNow() : undefined);
    setLoadedScope(currentScope);
    setLoadFailed(false);
  }, [wallNow]);

  const reloadSnapshot = useCallback(() => {
    setSnapshotEpoch((n) => n + 1);
  }, []);

  useEffect(() => {
    if (!row || !scope) return;
    const controller = new AbortController();
    void client.timeline(row, { limit: PAGE_LIMIT }, controller.signal).then(
      (page) => {
        if (!controller.signal.aborted) applySnapshot(page, scope);
      },
      () => {
        if (!controller.signal.aborted) setLoadFailed(true);
      },
    );
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [client, scope, snapshotEpoch]);

  const handleFrame = useCallback((frame: LiveChatFrame) => {
    if (frame.type === "item_upsert") {
      setItemsById((prev) => applyItemUpsert(prev, frame));
      if (frame.item.status === "streaming" || frame.item.status === "pending") {
        setWorking(true);
      }
      refreshRoster();
    } else if (frame.type === "item_delta") {
      setItemsById((prev) => applyItemDelta(prev, frame));
    }
  }, [refreshRoster]);

  useLiveStream(
    loadedScope === scope ? row : undefined,
    client,
    loadedScope === scope ? headRev : undefined,
    handleFrame,
    reloadSnapshot,
  );

  const questionsKey = useMemo(() => ["live-questions", scope] as const, [scope]);
  const stepsKey = useMemo(() => ["live-steps", scope] as const, [scope]);
  const questions = useQuery({
    queryKey: questionsKey,
    enabled: row !== undefined,
    retry: false,
    queryFn: ({ signal }) => row ? client.questions(row, signal) : Promise.reject(new Error("Missing agent.")),
  });
  const stepsQuery = useQuery({
    queryKey: stepsKey,
    enabled: row !== undefined,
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
    if (!questions.isFetchedAfterMount) return [];
    const rows = questions.data ?? [];
    if (!inFlightQuestionIds?.length) return rows;
    const hidden = new Set(inFlightQuestionIds);
    return rows.filter((q) => !hidden.has(q.id));
  }, [inFlightQuestionIds, questions.data, questions.isFetchedAfterMount]);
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

  const ordered = useMemo(() => (row && loadedScope === scope ? orderedTimelineItems(itemsById) : []), [itemsById, loadedScope, row, scope]);
  const items = useMemo(
    () => (row ? ordered.map((local) => toBackendTimelineItem(local, row.agent)) : []),
    [ordered, row],
  );
  const pendingMessages = useMemo(
    () => (row ? pendingUserMessages(ordered, row.agent) : []),
    [ordered, row],
  );
  const suggestions = useMemo(() => latestSuggestions(ordered), [ordered]);
  const observedPublication = useMemo(() => latestAssistantSeq(ordered), [ordered]);
  const available = row !== undefined && loadedScope === scope && !loadFailed;
  const hasActive = available && (working || activeTurnId !== null || hasActiveItem(ordered));
  const stopUnconfirmed = stop.isError && stop.variables.grant.agent === agent;
  const unavailable = "This reply is unavailable.";
  const hasUnavailableReply = ordered.some(
    ({ item }) => item.kind === "assistant_message" && item.body_state === "unavailable",
  );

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
    if (!row || !nextBeforeSeq || loadingOlder) return;
    setReaderPull(reader);
    setLoadingOlder(true);
    const controller = new AbortController();
    void client.timeline(row, { beforeSeq: nextBeforeSeq, limit: PAGE_LIMIT }, controller.signal).then(
      (page) => {
        setItemsById((prev) => mergeTimelinePage(prev, page));
        setNextBeforeSeq(page.next_before_seq ?? null);
      },
      () => undefined,
    ).finally(() => {
      setLoadingOlder(false);
    });
  }, [client, loadingOlder, nextBeforeSeq, row]);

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
    serverClockOffsetMs,
    pendingMessages,
    canSend,
    canStop,
    available,
    observedPublication,
    loading: row !== undefined && loadedScope !== scope && !loadFailed,
    hasMoreOlder: nextBeforeSeq !== null,
    loadingOlder,
    readerLoadingOlder: readerPull && loadingOlder,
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
        {(hasUnavailableReply || sendError !== undefined || stopUnconfirmed) && (
          <div className="px-4 py-1 text-sm text-muted-foreground">
            {hasUnavailableReply && <p>{unavailable}</p>}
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
