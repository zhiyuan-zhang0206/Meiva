"use client";

import { useInfiniteQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useRef, useState, type SubmitEvent } from "react";

import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";

import { NodeRequestError, prepareMessage, type CancelTurn, type NodeClient, type NodeTurn } from "./api";
import { hashPendingContent, loadPendingSends, storePendingSends, type PendingSend, type PendingSendIO } from "@/lib/transport/api";

interface ConversationProps {
  readonly agent: string;
  readonly client: NodeClient;
  readonly journalIO: PendingSendIO | null;
}

export function NodeConversation({ agent, client, journalIO }: ConversationProps) {
  const t = useTranslations("node");
  const queryClient = useQueryClient();
  const [drafts, setDrafts] = useState(() => new Map<string, string>());
  const [pending, setPending] = useState<Map<string, PendingSend> | null>(() => {
    try { return journalIO ? loadPendingSends(journalIO.storage) : null; } catch { return null; }
  });
  const preparing = useRef(false);
  const [issue, setIssue] = useState<"sendJournalUnavailable" | "retryTextMismatch" | null>(null);
  const draft = drafts.get(agent) ?? "";
  const attempt = pending?.get(agent);
  const timeline = useInfiniteQuery({
    queryKey: ["node", "timeline", agent],
    queryFn: ({ pageParam, signal }) => client.timeline(agent, pageParam, signal),
    initialPageParam: 0,
    getNextPageParam: (page) => page.next_after_id,
    refetchInterval: (query) => query.state.status === "error" ? false : 2000,
  });
  const send = useMutation({
    mutationFn: client.send,
    onSuccess: (_, message) => {
      if (!journalIO) return;
      try {
        const remaining = loadPendingSends(journalIO.storage);
        if (remaining.get(message.agent)?.key === message.operation_key) {
          remaining.delete(message.agent);
          storePendingSends(journalIO.storage, remaining);
        }
        setPending(remaining);
        setDrafts((previous) => new Map(previous).set(message.agent, ""));
      } catch {
        setIssue("sendJournalUnavailable");
      }
      return queryClient.invalidateQueries({ queryKey: ["node", "timeline", message.agent] });
    },
  });
  const failure = send.isError && send.variables.agent === agent;
  const fenced = send.error instanceof NodeRequestError && send.error.legacyOperationFenced;
  const entries = timeline.data?.pages.flatMap((page) => page.entries) ?? [];

  async function sendWithJournal() {
    if (!journalIO || preparing.current || send.isPending || pending === null || !draft.trim()) return;
    preparing.current = true;
    setIssue(null);
    try {
      const message = attempt ? { agent, content: draft, operation_key: attempt.key } : prepareMessage(agent, draft);
      const digest = await hashPendingContent(journalIO.subtle, message.operation_key, draft);
      if (attempt && digest !== attempt.digest) {
        setIssue("retryTextMismatch");
        return;
      }
      if (!attempt) {
        const journal = new Map(pending).set(agent, { key: message.operation_key, digest });
        storePendingSends(journalIO.storage, journal);
        setPending(journal);
      }
      await send.mutateAsync(message).catch(() => undefined);
    } catch {
      setIssue("sendJournalUnavailable");
    } finally {
      preparing.current = false;
    }
  }

  function submit(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault();
    void sendWithJournal();
  }

  return (
    <section className="space-y-4 border-t border-border pt-4" aria-labelledby="node-timeline">
      <div className={cn("items-center justify-between", FLEX)}>
        <h2 id="node-timeline" className="font-semibold">{t("timeline")}</h2>
        <Button variant="outline" disabled={timeline.isFetching} onClick={() => void timeline.refetch()}>
          {t("refresh")}
        </Button>
      </div>
      {timeline.isError && <p role="alert">{t("timelineUnavailable")}</p>}
      {timeline.isPending && <p role="status">{t("loadingTimeline")}</p>}
      {timeline.isSuccess && entries.length === 0 && <p>{t("emptyTimeline")}</p>}
      <ol className="space-y-3">
        {entries.map((entry) => (
          <Turn key={`${agent}:${entry.inbox_id_decimal ?? entry.inbox_id}`} agent={agent} client={client} entry={entry} />
        ))}
      </ol>
      {timeline.hasNextPage && (
        <Button variant="outline" disabled={timeline.isFetching} onClick={() => void timeline.fetchNextPage()}>
          {t("loadMore")}
        </Button>
      )}
      <form onSubmit={submit} className="space-y-2 rounded-xl border border-border bg-card p-3">
        <label htmlFor="node-message" className="text-sm font-medium">{t("message")}</label>
        <Textarea
          id="node-message"
          className="min-h-20"
          maxLength={8_000}
          value={draft}
          readOnly={send.isPending}
          onChange={(event) => {
            const content = event.currentTarget.value;
            setDrafts((previous) => new Map(previous).set(agent, content));
          }}
        />
        {attempt && !draft && <p role="status">{t("reenterRetryText")}</p>}
        {(pending === null || issue) && <p role="alert" className="text-sm text-destructive">{t(issue ?? "sendJournalUnavailable")}</p>}
        {failure && <p role="alert" className="text-sm text-destructive">{t(fenced ? "legacyRetryFenced" : "sendUnconfirmed")}</p>}
        <Button type="submit" disabled={pending === null || send.isPending || !draft.trim()}>
          {t(attempt ? "retryMessage" : "sendMessage")}
        </Button>
      </form>
    </section>
  );
}

function Turn({ agent, client, entry }: {
  readonly agent: string;
  readonly client: NodeClient;
  readonly entry: NodeTurn;
}) {
  const t = useTranslations("node");
  const queryClient = useQueryClient();
  const cancel = useMutation({
    mutationFn: client.cancel,
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["node", "timeline", agent] }),
  });
  const { generation, inbox_id_decimal } = entry;
  const target: CancelTurn | null = generation === undefined || !Number.isSafeInteger(generation) || inbox_id_decimal === undefined
    ? null
    : { agent, generation, inbox_id_decimal };
  const requested = cancel.data?.cancel_requested ?? entry.cancel_requested ?? false;
  const status = entry.status === "running" ? cancel.data?.status ?? entry.status : entry.status;

  return (
    <li className="space-y-3 rounded-xl border border-border bg-card px-4 py-3">
      <div className={cn("items-baseline justify-between gap-4 text-sm", FLEX)}>
        <span className="font-semibold">{t("input")}</span>
        <span className="text-muted-foreground">{t(`status.${status}`)}</span>
      </div>
      <p className="whitespace-pre-wrap break-words">{entry.input}</p>
      {status === "running" && target && !requested && (
        <Button variant="outline" disabled={cancel.isPending} onClick={() => cancel.mutate(target)}>
          {t("stopTurn")}
        </Button>
      )}
      {status === "running" && requested && <p role="status">{t("stopRequested")}</p>}
      {status === "running" && !requested && cancel.isError && <p role="alert">{t("stopUnconfirmed")}</p>}
      {status === "reconciliation_required" && requested && (
        <p className="text-sm text-muted-foreground">{t("stopNeedsReview")}</p>
      )}
      {entry.reply !== null && (
        <div className="space-y-1 border-t border-border pt-3">
          <p className="text-sm font-semibold">{t("reply")}</p>
          <p className="whitespace-pre-wrap break-words">{entry.reply}</p>
        </div>
      )}
      {entry.reply_unavailable && <p className="text-sm text-muted-foreground">{t("replyUnavailable")}</p>}
    </li>
  );
}
