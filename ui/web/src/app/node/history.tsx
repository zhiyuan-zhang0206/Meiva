"use client";

import { useInfiniteQuery } from "@tanstack/react-query";
import { useFormatter, useTranslations } from "next-intl";
import { useState } from "react";

import { Button } from "@/components/ui/button";

import type { NodeClient } from "./api";

export function NodeHistory({ agent, client, archive }: {
  readonly agent: string;
  readonly client: NodeClient;
  readonly archive: boolean;
}) {
  const t = useTranslations("node");
  const format = useFormatter();
  const [open, setOpen] = useState(archive);
  const history = useInfiniteQuery({
    queryKey: ["node", "history", agent],
    queryFn: ({ pageParam, signal }) => client.history(agent, pageParam, signal),
    initialPageParam: "0",
    getNextPageParam: (page) => page.next_after_id,
    enabled: open,
  });
  const entries = history.data?.pages.flatMap((page) => page.entries) ?? [];

  return (
    <details className="space-y-3 border-t border-border pt-4" open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary className="cursor-pointer font-semibold">{t("history")}</summary>
      {open && history.isPending && <p role="status">{t("loadingHistory")}</p>}
      {history.isError && (
        <div className="space-y-2">
          <p role="alert">{t("historyUnavailable")}</p>
          <Button variant="outline" onClick={() => void history.refetch()}>{t("refresh")}</Button>
        </div>
      )}
      {history.isSuccess && entries.length === 0 && <p>{t("emptyHistory")}</p>}
      <ol className="space-y-3">
        {entries.map((entry) => (
          <li key={entry.publication_id} className="space-y-2 rounded-xl border border-border bg-card px-4 py-3">
            <p className="space-x-2 text-sm text-muted-foreground">
              <time dateTime={entry.created_at}>
                {format.dateTime(new Date(entry.created_at), { dateStyle: "medium", timeStyle: "short" })}
              </time>
              {!entry.seen && <span>{t("historicalReplyUnseen")}</span>}
            </p>
            {entry.reply_unavailable
              ? <p className="text-muted-foreground">{t("historicalReplyUnavailable")}</p>
              : <p className="whitespace-pre-wrap break-words">{entry.content}</p>}
          </li>
        ))}
      </ol>
      {history.hasNextPage && (
        <Button variant="outline" disabled={history.isFetching} onClick={() => void history.fetchNextPage()}>
          {t("loadMore")}
        </Button>
      )}
    </details>
  );
}
