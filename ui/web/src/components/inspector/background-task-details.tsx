"use client";

import { useQuery } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import { useTranslations } from "next-intl";
import { useEffect, useRef } from "react";

import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import { ApiError } from "@/lib/transport/api";
import { useApi } from "@/lib/transport/transport-context";

const INLINE_SHELL_TAIL_LINES = 100;
const INLINE_SHELL_POLL_MS = 3_000;
const STICK_BOTTOM_THRESHOLD_PX = 40;

export function BackgroundTaskDetails({
  id, agentId, sessionId,
}: {
  id: string;
  agentId: number;
  sessionId: number;
}) {
  const client = useApi();
  const t = useTranslations("inspector");
  const capture = useQuery({
    queryKey: ["inspector-shell-capture", agentId, sessionId, INLINE_SHELL_TAIL_LINES],
    queryFn: ({ signal }) =>
      client.getAgentShell(agentId, sessionId, INLINE_SHELL_TAIL_LINES, signal),
    gcTime: 0,
    staleTime: 0,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchInterval: INLINE_SHELL_POLL_MS,
  });

  const output = capture.data ? capture.data.lines.join("\n") : undefined;
  const scrollRef = useRef<HTMLPreElement>(null);
  const stickRef = useRef(true);

  const onScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    stickRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < STICK_BOTTOM_THRESHOLD_PX;
  };

  useEffect(() => {
    if (stickRef.current && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [output]);

  const status = capture.error instanceof ApiError ? capture.error.status : undefined;
  const errorText = status === 401 || status === 403 ? "taskForbidden"
    : status === 404 || status === 410 ? "taskExpired"
      : status === 503 ? "taskOffline" : "loadFailed";

  return (
    <div id={id} className="space-y-2 border-t border-border px-2.5 py-2" aria-busy={capture.isFetching}>
      {capture.isPending && <p role="status">{t("loadingTaskOutput")}</p>}
      {capture.data && (
        output ? (
          <pre
            ref={scrollRef}
            onScroll={onScroll}
            data-testid="inline-shell-output"
            className="max-h-64 overflow-auto whitespace-pre-wrap break-all rounded border border-border bg-background p-2 font-mono text-[11px] leading-relaxed"
          >
            {output}
          </pre>
        ) : (
          <p className="text-muted-foreground">{t("noTaskOutput")}</p>
        )
      )}
      {capture.isError && (
        <p role="status" className="text-destructive">
          {t(errorText)}
        </p>
      )}
      {!capture.isPending && (
        <div className={cn(FLEX, "flex-wrap items-center gap-x-3 gap-y-1 text-xs")}>
          <button
            type="button"
            className={cn(FLEX, "items-center gap-1 underline underline-offset-2 disabled:opacity-50")}
            disabled={capture.isFetching}
            onClick={() => void capture.refetch()}
          >
            <RefreshCw className={cn("size-3", capture.isFetching && "animate-spin")} aria-hidden />
            {t("refreshTask")}
          </button>
        </div>
      )}
    </div>
  );
}
