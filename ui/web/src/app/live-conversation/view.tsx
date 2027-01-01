"use client";

import type { SentFile } from "@/lib/contracts/types";
import { BROWSER_SEND_PREFIX, USER_SEND_OPERATION_PREFIX } from "@/lib/contracts/constants-generated";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useState } from "react";

import { errMsg } from "@/lib/contracts/errors";
import { isHostQuote, toHostQuoteInput, type AgentUuid, type AnswerQuestions, type ChatQuote, type QuestionDisplay } from "@/lib/contracts/types";
import { ApiError } from "@/lib/transport/api";
import { CONVERSATION_RETENTION_MS } from "@/lib/layout/switch-budget";
import { seedHostFile } from "@/lib/context/host-file-url";
import { spacedReads, useWatchedFiles } from "@/lib/context/watched-files";
import { useLocalSends } from "@/lib/state/local-sends";
import { useStagedUploads } from "@/lib/state/staged-uploads";
import { useStore } from "@/lib/state/store";
import type { LiveChatClient, AppliedAt } from "@/lib/transport/host/live";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";
import { questionBatchIntent, usePage, useWallNow, type QuestionSubmitFeedback } from "@/lib/transport/transport-context";

import { parseServerTimestampMs } from "@/components/timeline/model/reasoning-clock";
import { placeMessages } from "./timeline/message-placement";
import { questionsQueryKey, refreshStaleQuestionsSteps, stepsQueryKey } from "./questions-steps";
import { orderedTimelineItems } from "./timeline/timeline";
import {
  applyLiveFrame,
  prependOlder,
  reconcileTail,
  retainTimeline,
  timelineQueryKey,
  type CachedTimeline,
  type HistoryCursor,
} from "./timeline/timeline-cache";
import {
  hasWaitingInput,
  itemsInContextOrder,
  latestSuggestions,
  tailSeq,
  toBackendTimelineItem,
} from "./timeline/timeline-view-model";
import { reconnectDelay, useLiveStream, type ConversationFrame } from "./use-live-stream";

const PAGE_LIMIT = 128;
// Few, so that a conversation that cannot be read says so within seconds.
const FIRST_READ_RETRIES = 3;

function isAttachmentUnavailable(error: unknown): boolean {
  return error instanceof ApiError && (error.code === "attachment_unavailable" ||
    (error.status === 404 && error.detail === "attachment is unavailable"));
}

/** Why a send failed, in words that tell the cases apart. */
export function sendFailureReason(error: unknown): string {
  if (isAttachmentUnavailable(error)) return "An attachment is no longer available on the server. Retry or remove it.";
  if (error instanceof ApiError) {
    if (error.status === 401) return "Your sign-in expired.";
    if (error.status < 500) return `Rejected: ${(error.detail ?? error.message).replace(/\.?$/, ".")}`;
    // A 503 names a lost answer as unconfirmed; without that, nothing was passed on.
    const maybeSent = error.status !== 503 || (error.detail?.includes("unconfirmed") ?? false);
    return maybeSent
      ? "No answer from the agent's machine. It may have been sent."
      : "The agent's machine can't be reached.";
  }
  if (error instanceof DOMException && error.name === "TimeoutError") return "No answer in time. It may have been sent.";
  return "Couldn't connect.";
}

export function useLiveConversation(
  row: LiveChatAgent | undefined,
  client: LiveChatClient,
  beginAnswering: (agent: AgentUuid) => (applied: AppliedAt | undefined) => void = () => () => undefined,
  // False while the Host of `row` cannot be reached: what was read stays, nothing is asked.
  reachable = true,
) {
  const wallNow = useWallNow();
  const { page } = usePage();
  const queryClient = useQueryClient();
  const [olderRequest, setOlderRequest] = useState<{ scope: string; cursor: HistoryCursor; reader: boolean }>();
  const [inFlightQuestions, setInFlightQuestions] = useState<ReadonlyMap<string, readonly number[]>>(() => new Map());
  const [questionFeedbacks, setQuestionFeedbacks] = useState<ReadonlyMap<string, QuestionSubmitFeedback>>(() => new Map());

  const scope = row ? `${row.node}:${row.agent}:${row.harness}:${row.alias ?? ""}` : undefined;
  const canSend = row !== undefined;
  const readable = row !== undefined && reachable;

  const timelineKey = useMemo(() => timelineQueryKey(scope), [scope]);
  const timeline = useQuery({
    queryKey: timelineKey,
    enabled: readable,
    staleTime: 0,
    gcTime: CONVERSATION_RETENTION_MS,
    // Only the first read is retried: until it succeeds the page has nothing to show and no stream
    // to reconnect.
    retry: (failures, error) => failures < FIRST_READ_RETRIES &&
      !(error instanceof ApiError && !error.retryable) &&
      queryClient.getQueryData(timelineKey) === undefined,
    retryDelay: reconnectDelay,
    // The reducers already keep unchanged rows, and the row Map, by reference.
    structuralSharing: false,
    queryFn: async ({ signal }) => {
      if (!row) throw new Error("Missing agent.");
      const atRequest = queryClient.getQueryData<CachedTimeline>(timelineKey);
      const settledSends = new Set((useLocalSends.getState().byAgent[row.agent] ?? [])
        .filter((sent) => sent.accepted).map((sent) => sent.id));
      const page = await client.timeline(row, { limit: PAGE_LIMIT }, signal);
      const serverMs = Date.parse(page.server_now);
      // Read the cache again: stream frames may have landed while the page was in flight.
      return {
        ...reconcileTail(
          queryClient.getQueryData<CachedTimeline>(timelineKey),
          atRequest,
          page,
          Number.isFinite(serverMs) ? serverMs - wallNow() : undefined,
        ),
        settledSends,
      };
    },
  });
  const cached = row ? timeline.data : undefined;
  const loadFailed = row !== undefined && timeline.isError;
  const { refetch: refetchTimeline } = timeline;
  const loadFailure = useMemo(
    () => (loadFailed && cached === undefined ? { retry: () => { void refetchTimeline(); } } : undefined),
    [cached, loadFailed, refetchTimeline],
  );
  const historyCursor = cached?.resyncRequired ? null : cached?.historyCursor ?? null;
  const activeTurnId = cached?.run.activeTurnId ?? null;
  const working = cached?.run.status === "running";
  // Derived from the cursor, so the older rows and the end of the read land in the same render.
  const loadingOlder = olderRequest !== undefined && olderRequest.scope === scope && olderRequest.cursor === historyCursor;

  useEffect(() => {
    if (scope !== undefined) retainTimeline(queryClient, scope);
  }, [queryClient, scope]);

  const reloadSnapshot = useCallback(() => {
    void queryClient.refetchQueries({ queryKey: timelineKey, exact: true });
  }, [queryClient, timelineKey]);

  // The host cannot replay the changes to retained rows. The next tail read replaces
  // them, including when the read began before the stream reported the gap.
  const resyncSnapshot = useCallback(() => {
    queryClient.setQueryData<CachedTimeline>(timelineKey, (current) =>
      current && !current.resyncRequired ? { ...current, resyncRequired: true } : current,
    );
    void queryClient.refetchQueries({ queryKey: timelineKey, exact: true }, { cancelRefetch: false });
  }, [queryClient, timelineKey]);

  const handleFrame = useCallback((frame: ConversationFrame) => {
    if (frame.type === "resync") return;
    if (frame.type === "questions_steps") {
      refreshStaleQuestionsSteps(queryClient, scope, frame);
    } else {
      queryClient.setQueryData<CachedTimeline>(timelineKey, (current) => current && applyLiveFrame(current, frame));
    }
  }, [queryClient, scope, timelineKey]);

  const shownFiles = useWatchedFiles(row ? `${row.agent}:${row.node}` : undefined);
  const readChangedFile = useMemo(
    () => spacedReads((queryKey) => queryClient.invalidateQueries({ queryKey, exact: true })),
    [queryClient],
  );

  useLiveStream(
    cached && reachable ? row : undefined,
    client,
    page,
    cached?.headRev,
    handleFrame,
    resyncSnapshot,
    shownFiles,
    readChangedFile,
  );

  const questionsKey = useMemo(() => questionsQueryKey(scope), [scope]);
  const stepsKey = useMemo(() => stepsQueryKey(scope), [scope]);
  const questions = useQuery({
    queryKey: questionsKey,
    enabled: readable,
    staleTime: 0,
    retry: false,
    queryFn: ({ signal }) => row ? client.questions(row, signal) : Promise.reject(new Error("Missing agent.")),
  });
  const stepsQuery = useQuery({
    queryKey: stepsKey,
    enabled: readable,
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
    const rows = questions.data;
    if (!rows || !inFlightQuestionIds?.length) return rows;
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

    const finishAnswering = beginAnswering(targetRow.agent);
    try {
      const result = await client.answerQuestions(targetRow, body, operationKey);
      finishAnswering(result.kind === "changed" ? undefined : result.applied);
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
      finishAnswering(undefined);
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
  }, [beginAnswering, client, queryClient, questionsKey, row, scope]);

  const stop = useMutation({
    mutationFn: ({ grant, turnId }: { grant: LiveChatAgent; turnId: string }) => client.stop(grant, turnId),
    onSuccess: reloadSnapshot,
    onError: (error) => console.warn("[live-chat] stop failed", error),
  });

  const itemsById = cached?.itemsById;
  const ordered = useMemo(() => (itemsById ? orderedTimelineItems(itemsById) : []), [itemsById]);
  const rows = useMemo(
    () => (row ? itemsInContextOrder(ordered).map((local) => toBackendTimelineItem(local, row.agent)) : []),
    [ordered, row],
  );
  const sends = useLocalSends((s) => row ? s.byAgent[row.agent] : undefined);
  const settledSends = cached?.settledSends;
  const turnStartedAt = working ? parseServerTimestampMs(cached.run.turnStartedAt) : null;
  const activeTurnInboxIds = cached?.run.activeTurnInboxIds;
  const { items, waiting: pendingMessages, unread } = useMemo(
    () => placeMessages(rows, (sends ?? []).filter((sent) => !settledSends?.has(sent.id)), turnStartedAt, activeTurnInboxIds),
    [rows, sends, settledSends, turnStartedAt, activeTurnInboxIds],
  );
  // The page's copy of a message is done once its row is here.
  const agent = row?.agent;
  useEffect(() => {
    if (agent === undefined || !sends?.length) return;
    const done = new Set(settledSends);
    for (const item of rows) if (item.browser_send_id) done.add(item.browser_send_id);
    useLocalSends.getState().remove(agent, done);
  }, [agent, rows, sends, settledSends]);
  const doubtful = useLocalSends((s) => row ? s.doubtful[row.agent] : undefined);
  useEffect(() => {
    if (agent === undefined || !doubtful?.length) return;
    const seen = new Set(rows.map((item) => item.browser_send_id));
    const arrived = doubtful.filter((id) => seen.has(BROWSER_SEND_PREFIX + id));
    if (arrived.length > 0) useLocalSends.getState().arrived(agent, new Set(arrived));
  }, [agent, rows, doubtful]);
  const suggestions = useMemo(() => latestSuggestions(ordered), [ordered]);
  const observedTailSeq = useMemo(() => tailSeq(ordered), [ordered]);
  const available = cached !== undefined && !loadFailed && reachable;
  const hasActive = available && (working || hasWaitingInput(ordered) || unread);
  const canStop = available && row?.capabilities.stop === true && activeTurnId !== null;

  const serverClockOffsetMs = cached?.serverClockOffsetMs;

  /** Draws the message, then posts it; false when the host did not take it. */
  async function submit(content: string, files: readonly SentFile[], clientMessageId: string, quote?: ChatQuote) {
    if (!row || !canSend || (files.length > 0 && row.capabilities.attachments !== true) ||
        (quote !== undefined && (!isHostQuote(quote) || quote.source_agent_id !== row.agent))) return false;
    const hostQuote = quote && isHostQuote(quote) ? quote : undefined;
    const reference = hostQuote && toHostQuoteInput(hostQuote);
    const target = row.agent;
    const id = BROWSER_SEND_PREFIX + clientMessageId;
    let post: ReturnType<LiveChatClient["prepareSubmit"]>;
    try {
      post = client.prepareSubmit(row);
    } catch (error: unknown) {
      console.warn("[live-chat] send failed", error);
      useLocalSends.getState().explain(clientMessageId, sendFailureReason(error));
      return false;
    }
    const sent = useLocalSends.getState();
    // `waited` are the files that were still uploading at the click.
    const drawn = (list: readonly SentFile[], waited: ReadonlySet<Blob>) => list.map((file) => {
      seedHostFile(queryClient, target, file.id, file.blob);
      return {
        name: file.name, size: file.size, content_type: file.contentType,
        url: `host-attachment:${target}:${file.id}`, sending: waited.has(file.blob),
      };
    });
    const waited = new Set(files.filter((file) => file.upload !== undefined).map((file) => file.blob));
    const uploads = waited.size > 0 ? Promise.all(files.map((file) => file.upload ?? Promise.resolve(file))) : undefined;
    // Awaited in turn, which may be long after it failed.
    void uploads?.catch(() => undefined);
    const hostNow = () => wallNow() + (serverClockOffsetMs ?? 0);
    sent.add(target, {
      id,
      content,
      quote: hostQuote ?? null,
      files: drawn(files, waited),
      sentAt: hostNow(),
      accepted: false,
    });
    const posting: { fileIds?: readonly string[] } = {};
    const deliver = (ready: readonly SentFile[]) => {
      const fileIds = ready.map((file) => file.id);
      posting.fileIds = fileIds;
      sent.posting(target, id, hostNow(), drawn(ready, waited));
      return post(USER_SEND_OPERATION_PREFIX + clientMessageId, content, reference, fileIds, "steer");
    };
    try {
      // Waiting for uploads inside the queue keeps the Agent's messages in the order sent.
      const receipt = await sent.inOrder(target, () => uploads ? uploads.then(deliver) : deliver(files));
      // A compaction command is queued as work, so no timeline row will ever replace it.
      if (receipt.kind === "compact_queued") sent.remove(target, new Set([id]));
      else {
        sent.accept(target, id);
        // A repeat of a message the host already holds publishes no row, so read it.
        if (!receipt.inserted) reloadSnapshot();
      }
    } catch (error: unknown) {
      console.warn("[live-chat] send failed", error);
      // Its Agent or the session is gone, and with it the composer to return the message to.
      if (!sent.holds(target, id)) return true;
      if (posting.fileIds === undefined) {
        sent.remove(target, new Set([id]));
        sent.explain(clientMessageId, errMsg(error));
        return false;
      }
      // The answer can be lost after the host took the message; its row then settles it.
      const delivered = Array.from(queryClient.getQueryData<CachedTimeline>(timelineKey)?.itemsById.values() ?? [])
        .some(({ item }) => item.meta?.browser_send_id === id);
      sent.remove(target, new Set([id]));
      if (!delivered) {
        if (isAttachmentUnavailable(error)) {
          useStagedUploads.getState().invalidate(
            target, posting.fileIds, "Attachment is no longer on the server. Retry to re-upload.",
          );
        } else {
          // Its row may still come; the composer then takes the returned message out again.
          sent.doubt(target, clientMessageId);
        }
        sent.explain(clientMessageId, sendFailureReason(error));
        return false;
      }
    }
    return true;
  }

  const loadOlder = useCallback((reader: boolean) => {
    if (!row || !scope || !historyCursor || loadingOlder) return;
    const request = { scope, cursor: historyCursor, reader };
    setOlderRequest(request);
    void client.timeline(row, { beforeSeq: request.cursor.beforeSeq, limit: PAGE_LIMIT }, new AbortController().signal).then(
      (page) => {
        queryClient.setQueryData<CachedTimeline>(timelineKey, (current) => current && prependOlder(current, request.cursor, page));
      },
      () => {
        setOlderRequest((current) => (current === request ? undefined : current));
      },
    );
  }, [client, loadingOlder, historyCursor, queryClient, row, scope, timelineKey]);

  return {
    run: cached?.run,
    items,
    suggestions,
    hasActiveWork: hasActive,
    attachedRunning: available && working,
    // A running turn that has no start yet says so: no other time tells when it began.
    activeTurnStartedAt: working ? cached.run.turnStartedAt : null,
    serverClockOffsetMs,
    pendingMessages,
    canSend,
    canStop,
    available,
    observedTailSeq,
    loading: readable && cached === undefined && !loadFailed,
    loadFailure,
    // Retained rows are on screen while the tail is read again.
    revalidating: cached !== undefined && timeline.isFetching,
    hasMoreOlder: historyCursor !== null,
    loadingOlder,
    readerLoadingOlder: loadingOlder && olderRequest.reader,
    loadOlder,
    submit,
    pendingQuestions,
    questionFeedback,
    inFlightQuestionIds,
    answerQuestions,
    applyQuestions,
    refreshQuestions,
    steps: stepsQuery.isError ? undefined : stepsQuery.data,
    stop: () => {
      if (row && activeTurnId !== null && canStop) stop.mutate({ grant: row, turnId: activeTurnId });
    },
  };
}
