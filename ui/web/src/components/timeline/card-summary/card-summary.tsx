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
} from "../model/reasoning-clock";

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

export function agentChatTitle(item: BackendTimelineItem): string {
  const suffix = item.partial ? " (streaming…)" : "";
  return `Meiva${suffix}`;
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
  parentCall,
  now,
  live,
}: {
  item: BackendTimelineItem;
  parentCall?: BackendTimelineItem;
  now: number;
  live: boolean;
}) {
  switch (item.kind) {
    case "reasoning":
      return <ThinkingSummary item={item} now={now} live={live} />;
    case "tool_call":
      return <CodeSummary item={item} now={now} live={live} />;
    case "tool_call_output":
      return <OutputSummary item={item} parentCall={parentCall} now={now} live={live} />;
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
  let label: string;
  const startedAt = itemStartedAtMs(item);
  const duration = itemDurationMs(item);
  if (live && isLiveReasoning(item) && startedAt !== null) {
    label = `Thinking for ${formatDuration(Math.max(0, now - startedAt))}`;
  } else if (duration !== null) {
    label = `Thought for ${formatDuration(duration)}`;
  } else {
    label = "Thinking";
  }

  return (
    <>
      <Sparkles className="size-3.5 shrink-0" />
      <span className={cn(DISCLOSURE_TITLE_CLS, "tabular-nums")}>{label}</span>
    </>
  );
}

// The tool behind a call, as both the call's row and its output's row name it: an external
// harness's tool by its name, an `execute_code` block by the SDK calls it made, if any.
function calledTool(call: BackendTimelineItem): { external: string | null; label: ReactNode } {
  const name = call.tool_name ?? call.source;
  if (name && name !== "execute_code") return { external: name, label: name };
  const { calls } = summarizeCode(call.sdk_calls);
  if (calls.length === 0) return { external: null, label: null };
  return {
    external: null,
    label: calls.map((c, i) => (
      <span key={c.method}>
        {i > 0 ? <span className="opacity-40"> · </span> : null}
        <CallBadge call={c} />
      </span>
    )),
  };
}

function SummaryTitle({ status, tool }: { status: string | null; tool: ReactNode }) {
  return (
    <span className={cn(DISCLOSURE_TITLE_CLS, "tabular-nums")}>
      {status}
      {status && tool ? <span className="opacity-60">{" · "}</span> : null}
      {tool}
    </span>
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
  const { external, label } = calledTool(item);

  let timing: string | null = null;
  const startedAt = itemStartedAtMs(item);
  const duration = itemDurationMs(item);
  if (live && isLiveCode(item) && startedAt !== null) {
    timing = `Writing tool call for ${formatDuration(Math.max(0, now - startedAt))}`;
  } else if (duration !== null) {
    timing = `Wrote tool call for ${formatDuration(duration)}`;
  }

  return (
    <>
      {external ? renderToolIcon(external, "size-3.5 shrink-0") : <Code2 className="size-3.5 shrink-0" />}
      <SummaryTitle status={timing ?? (label ? null : "Tool call")} tool={label} />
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
  parentCall,
  now,
  live,
}: {
  item: BackendTimelineItem;
  parentCall?: BackendTimelineItem;
  now: number;
  live: boolean;
}) {
  const startedAt = itemStartedAtMs(item);
  const duration = itemDurationMs(item);
  let ran: string | null = null;
  if (duration !== null) {
    ran = `Ran in ${formatDuration(duration)}`;
  } else if (live && isLiveExecution(item) && startedAt !== null) {
    ran = `Running for ${formatDuration(Math.max(0, now - startedAt))}`;
  }
  return (
    <>
      <Terminal className="size-3.5 shrink-0" />
      <SummaryTitle
        status={ran ?? "Output"}
        tool={parentCall ? calledTool(parentCall).label ?? "execute_code" : null}
      />
    </>
  );
}
