"use client";

import { skipToken, useQuery } from "@tanstack/react-query";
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

const ON_DEMAND_QUERY_OPTIONS = {
  gcTime: 0,
  retry: false,
  refetchOnWindowFocus: false,
  refetchOnReconnect: false,
  refetchInterval: false,
} as const;

export function BackgroundTaskDetails({
  id, agentId, task, legacyShellSessionId,
}: {
  id: string;
  agentId: number;
  task: BackgroundTask;
  legacyShellSessionId?: number;
}) {
  const client = useApi();
  const t = useTranslations("inspector");
  const [cursor, setCursor] = useState<string>();
  const result = useQuery({
    queryKey: ["inspector-background-task", agentId, task.task_id, cursor],
    queryFn: ({ signal }) => legacyShellSessionId === undefined
      ? client.getBackgroundTask(agentId, task.task_id, cursor, signal)
      : { kind: "shell" as const, shell_session_id: legacyShellSessionId, task },
    ...ON_DEMAND_QUERY_OPTIONS,
  });
  const detail = result.data;
  const shellSessionId = detail?.kind === "shell" ? detail.shell_session_id : undefined;
  const capture = useQuery({
    queryKey: ["inspector-shell-capture", agentId, shellSessionId],
    queryFn: shellSessionId === undefined
      ? skipToken
      : ({ signal }) => client.getAgentShell(agentId, shellSessionId, undefined, signal),
    ...ON_DEMAND_QUERY_OPTIONS,
  });
  const outputResult = shellSessionId === undefined ? result : capture;
  const output = detail?.kind === "subagent" ? detail.output : capture.data?.lines.join("\n");
  const status = outputResult.error instanceof ApiError ? outputResult.error.status : undefined;
  const errorText = status === 401 || status === 403 ? "taskForbidden"
    : status === 404 || status === 410 ? "taskExpired"
      : status === 503 ? "taskOffline" : "loadFailed";
  return (
    <div id={id} className="space-y-2 border-t border-border px-2.5 py-2" aria-busy={outputResult.isFetching}>
      {task.summary && <p className="break-words text-muted-foreground">{task.summary}</p>}
      {outputResult.isPending && <p role="status">{t("loadingTaskOutput")}</p>}
      {outputResult.isError && <p role="status">{t(errorText)}</p>}
      {!result.isError && detail?.kind === "unavailable" && (
        <p role="status">{t(UNAVAILABLE_LABEL[detail.reason])}</p>
      )}
      {outputResult.isSuccess && (detail?.kind === "shell" || detail?.kind === "subagent") && (
        output ? (
          <pre className="max-h-44 overflow-auto whitespace-pre-wrap break-all rounded border border-border bg-background p-2 font-mono text-[11px] leading-relaxed">
            {output}
          </pre>
        ) : <p className="text-muted-foreground">{t("noTaskOutput")}</p>
      )}
      {!result.isPending && (
        <div className={cn(FLEX, "flex-wrap items-center gap-x-3 gap-y-1 text-xs")}>
          <button type="button" className="underline underline-offset-2" disabled={outputResult.isFetching} onClick={() => void outputResult.refetch()}>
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
