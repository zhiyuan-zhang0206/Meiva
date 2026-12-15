"use client";

import {
  Bot,
  ChevronRight,
  Code2,
  FilePen,
  FileText,
  Search,
  Sparkles,
  Terminal,
  Wrench,
  type LucideIcon,
} from "lucide-react";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";

import type { BackendTimelineItem } from "@/lib/contracts/types";
import {
  formatDuration,
  summarizeCode,
  type SdkCall,
} from "@/lib/format/item-summary";
import { cn } from "@/lib/format/utils";

import {
  isLiveCode,
  isLiveExecution,
  isLiveReasoning,
  itemDurationMs,
  itemStartedAtMs,
} from "../../model/reasoning-clock";

export const DISCLOSURE_TITLE_CLS =
  "truncate group-hover/disclosure:text-foreground group-focus-visible/disclosure:text-foreground";

export function DisclosureChevron({ expanded }: { expanded: boolean }) {
  return (
    <ChevronRight
      aria-hidden="true"
      className={cn(
        "size-3.5 shrink-0",
        expanded
          ? "rotate-90 opacity-60"
          : "opacity-0 group-hover/disclosure:opacity-60 group-focus-visible/disclosure:opacity-60 pointer-coarse:opacity-60",
      )}
    />
  );
}

export function agentChatTitle(item: BackendTimelineItem): {
  title: string;
  titleKey: string;
  titleValues: Record<string, string>;
} {
  const suffixKey = item.partial ? "timeline.streamingSuffix" : "";
  const suffix = item.partial ? " (streaming…)" : "";
  return {
    title: `Meiva${suffix}`,
    titleKey: "agentChat",
    titleValues: { suffixKey },
  };
}

export function toolCallIcon(source: string | null | undefined): LucideIcon {
  if (!source || source === "execute_code") return Code2;
  switch (source) {
    case "command":
    case "Bash":
    case "run_command":
      return Terminal;
    case "patch":
    case "Edit":
    case "Write":
    case "MultiEdit":
    case "write_file":
    case "edit_file":
      return FilePen;
    case "Read":
    case "read_file":
      return FileText;
    case "Grep":
    case "Glob":
    case "web_search":
    case "search_web":
      return Search;
    case "Task":
    case "Agent":
    case "invoke_subagent":
      return Bot;
    default:
      return Wrench;
  }
}

function renderToolIcon(source: string | null | undefined, className: string): ReactNode {
  switch (source) {
    case "command":
    case "Bash":
    case "run_command":
      return <Terminal className={className} />;
    case "patch":
    case "Edit":
    case "Write":
    case "MultiEdit":
    case "write_file":
    case "edit_file":
      return <FilePen className={className} />;
    case "Read":
    case "read_file":
      return <FileText className={className} />;
    case "Grep":
    case "Glob":
    case "web_search":
    case "search_web":
      return <Search className={className} />;
    case "Task":
    case "Agent":
    case "invoke_subagent":
      return <Bot className={className} />;
    default:
      return <Wrench className={className} />;
  }
}

export function Summary({
  item,
  now,
  live,
}: {
  item: BackendTimelineItem;
  now: number;
  live: boolean;
}) {
  switch (item.kind) {
    case "agent_reasoning":
      return <ThinkingSummary item={item} now={now} live={live} />;
    case "agent_code":
      return <CodeSummary item={item} now={now} live={live} />;
    case "code_output":
      return <OutputSummary item={item} now={now} live={live} />;
    default:
      return null;
  }
}

function ThinkingSummary({
  item,
  now,
  live,
}: {
  item: BackendTimelineItem;
  now: number;
  live: boolean;
}) {
  const t = useTranslations("timeline");

  let label: string;
  const startedAt = itemStartedAtMs(item);
  const duration = itemDurationMs(item);
  if (live && isLiveReasoning(item) && startedAt !== null) {
    label = t("thinkingFor", { duration: formatDuration(Math.max(0, now - startedAt)) });
  } else if (duration !== null) {
    label = t("thoughtFor", { duration: formatDuration(duration) });
  } else {
    label = item.ownerWorkTurn && !item.partial ? t("thought") : t("thinking");
  }

  return (
    <>
      <Sparkles className="size-3.5 shrink-0" />
      <span className={cn(DISCLOSURE_TITLE_CLS, "tabular-nums")}>{label}</span>
    </>
  );
}

function CodeSummary({
  item,
  now,
  live,
}: {
  item: BackendTimelineItem;
  now: number;
  live: boolean;
}) {
  const t = useTranslations("timeline");
  const isExternalTool = Boolean(item.source && item.source !== "execute_code");
  const { calls } = summarizeCode(isExternalTool ? null : item.sdk_calls);

  let timing: string | null = null;
  const startedAt = itemStartedAtMs(item);
  const duration = itemDurationMs(item);
  if (live && isLiveCode(item) && startedAt !== null) {
    timing = t("writingToolCallFor", { duration: formatDuration(Math.max(0, now - startedAt)) });
  } else if (duration !== null) {
    timing = t("wroteToolCallFor", { duration: formatDuration(duration) });
  }

  if (timing === null && item.ownerWorkTurn) {
    timing = t(item.partial ? "writingToolCall" : "wroteToolCall");
  }

  if (isExternalTool) {
    return (
      <>
        {renderToolIcon(item.source, "size-3.5 shrink-0")}
        <span className={cn(DISCLOSURE_TITLE_CLS, "tabular-nums")}>
          {timing ? <>{timing}<span className="opacity-60">{" · "}</span></> : null}
          {item.source}
        </span>
      </>
    );
  }

  return (
    <>
      <Code2 className="size-3.5 shrink-0" />
      <span className={cn(DISCLOSURE_TITLE_CLS, "tabular-nums")}>
        {calls.length > 0 ? (
          <>
            {timing ? <>{timing}<span className="opacity-60">{" · "}</span></> : null}
            {calls.map((c, i) => (
              <span key={c.method}>
                {i > 0 ? <span className="opacity-40"> · </span> : null}
                <CallBadge call={c} />
              </span>
            ))}
          </>
        ) : (
          timing ?? t("toolCall")
        )}
      </span>
    </>
  );
}

export function CallBadge({ call }: { call: SdkCall }) {
  return (
    <span>
      <span className="text-foreground/80">{call.method}</span>
      <span className="opacity-60">{` × ${call.count}`}</span>
    </span>
  );
}

function OutputSummary({
  item,
  now,
  live,
}: {
  item: BackendTimelineItem;
  now: number;
  live: boolean;
}) {
  const t = useTranslations("timeline");
  const startedAt = itemStartedAtMs(item);
  const duration = itemDurationMs(item);
  let ran: string | null = null;
  if (duration !== null) {
    ran = t("ranIn", { duration: formatDuration(duration) });
  } else if (live && isLiveExecution(item) && startedAt !== null) {
    ran = t("runningFor", { duration: formatDuration(Math.max(0, now - startedAt)) });
  }
  return (
    <>
      <Terminal className="size-3.5 shrink-0" />
      <span className={cn(DISCLOSURE_TITLE_CLS, "tabular-nums")}>{ran ?? t(item.ownerWorkTurn?.active && item.partial ? "running" : "output")}</span>
    </>
  );
}
