"use client";

import { useQuery } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import Link from "next/link";
import { useState } from "react";

import type { BackgroundTask } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import { ApiError } from "@/lib/transport/api";
import { useApi } from "@/lib/transport/transport-context";

const UNAVAILABLE_LABEL = {
  expired: "taskExpired",
  forbidden: "taskForbidden",
  offline: "taskOffline",
  unsupported: "taskUnsupported",
} as const;

export function BackgroundTaskDetails({
  id, agentId, task, legacyShell,
}: {
  id: string;
  agentId: number;
  task: BackgroundTask;
  legacyShell: boolean;
}) {
  const client = useApi();
  const t = useTranslations("inspector");
  const [cursor, setCursor] = useState<string>();
  const result = useQuery({
    queryKey: ["inspector-background-task", agentId, task.task_id, cursor],
    queryFn: async ({ signal }) => {
      const detail = legacyShell
        ? { kind: "shell" as const, shell_session_id: Number(task.task_id.slice("shell:".length)), task }
        : await client.getBackgroundTask(agentId, task.task_id, cursor, signal);
      if (detail.kind !== "shell") return detail;
      signal.throwIfAborted();
      const shell = await client.getAgentShell(agentId, detail.shell_session_id, undefined, signal);
      return { ...detail, output: shell.lines.join("\n") };
    },
    gcTime: 0,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchInterval: false,
  });
  const detail = result.data;
  const status = result.error instanceof ApiError ? result.error.status : undefined;
  const errorText = status === 401 || status === 403 ? "taskForbidden"
    : status === 404 || status === 410 ? "taskExpired"
      : status === 503 ? "taskOffline" : "loadFailed";
  return (
    <div id={id} className="space-y-2 border-t border-border px-2.5 py-2" aria-busy={result.isFetching}>
      {task.summary && <p className="break-words text-muted-foreground">{task.summary}</p>}
      {result.isPending && <p role="status">{t("loadingTaskOutput")}</p>}
      {result.isError && <p role="status">{t(errorText)}</p>}
      {!result.isError && detail?.kind === "unavailable" && (
        <p role="status">{t(UNAVAILABLE_LABEL[detail.reason])}</p>
      )}
      {!result.isError && detail && detail.kind !== "unavailable" && (
        detail.output ? (
          <pre className="max-h-44 overflow-auto whitespace-pre-wrap break-all rounded border border-border bg-background p-2 font-mono text-[11px] leading-relaxed">
            {detail.output}
          </pre>
        ) : <p className="text-muted-foreground">{t("noTaskOutput")}</p>
      )}
      {!result.isPending && (
        <div className={cn(FLEX, "flex-wrap items-center gap-x-3 gap-y-1 text-xs")}>
          <button type="button" className="underline underline-offset-2" disabled={result.isFetching} onClick={() => void result.refetch()}>
            {t("refreshTask")}
          </button>
          {cursor !== undefined && (
            <button type="button" className="underline underline-offset-2" onClick={() => setCursor(undefined)}>
              {t("taskFirstPage")}
            </button>
          )}
          {detail?.kind === "subagent" && detail.next_cursor && (
            <button type="button" className="underline underline-offset-2" onClick={() => setCursor(detail.next_cursor ?? undefined)}>
              {t("taskNextPage")}
            </button>
          )}
          {detail?.kind === "shell" && (
            <Link prefetch={false} className="underline underline-offset-2" href={`/shell/${agentId}/${detail.shell_session_id}`}>
              {t("openShellMonitor")}
            </Link>
          )}
        </div>
      )}
    </div>
  );
}
