"use client";

import { Bot, CheckCircle2, Circle, CirclePause, MinusCircle } from "lucide-react";
import { useEffect, useRef } from "react";

import { QuotePreview } from "../quote-preview";
import { MessageAttachment, type AttachmentReader } from "@/components/content/attachments";
import { ScrollArea } from "@/components/ui/scroll-area";
import { WorkingRing } from "@/components/ui/working-ring";
import type { DockDescendant } from "@/lib/agents/live-tree";
import type {
  AgentStepsSnapshot,
  AgentUuid,
  ChatQuote,
  LiveShell,
  PendingChatMessage,
  StepItem,
} from "@/lib/contracts/types";
import { useNow } from "@/lib/format/now/use-now";
import { formatUptime } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { harnessDisplayName } from "@/lib/harness/harness";
import { FLEX, FLEX_1, FLEX_COL, MIN_W_0 } from "@/lib/layout/layout";
import { useWallNow } from "@/lib/transport/transport-context";

const DEFAULT_MAX_VISIBLE_ITEMS = 6;
const ROW_HEIGHT_REM = 2.0;
const DOCK_BODY_MAX_HEIGHT_CLASS = "max-h-[min(16rem,45dvh)] overscroll-y-contain";

export function userPending(items: readonly PendingChatMessage[]): PendingChatMessage[] {
  return items.filter((it) => it.sender === "user" || Boolean(it.files?.length));
}

function StepStatusIcon({ status }: { status: StepItem["status"] }) {
  switch (status) {
    case "done":
      return <CheckCircle2 aria-hidden className="size-3.5 shrink-0 text-muted-foreground/70" />;
    case "in_progress":
      return <WorkingRing className="text-muted-foreground" />;
    case "skipped":
      return <MinusCircle aria-hidden className="size-3.5 shrink-0 text-muted-foreground/50" />;
    case "pending":
      return <Circle aria-hidden className="size-3.5 shrink-0 text-muted-foreground/50" />;
    case "paused":
      return <CirclePause aria-hidden className="size-3.5 shrink-0 text-muted-foreground/50" />;
  }
}

export function StepsDockPanel({
  snapshot,
  expanded,
}: {
  snapshot: AgentStepsSnapshot;
  expanded: boolean;
}) {
  const activeRowRef = useRef<HTMLLIElement>(null);
  const steps = snapshot.steps;
  const goal = snapshot.goal !== null && snapshot.goal.trim().length > 0 ? snapshot.goal : null;
  const maxVisible = snapshot.max_visible_items || DEFAULT_MAX_VISIBLE_ITEMS;
  const inProgressIndex = steps.findIndex((step) => step.status === "in_progress");
  const activeIndex = inProgressIndex >= 0 ? inProgressIndex : steps.findIndex((step) => step.status === "paused");

  useEffect(() => {
    const row = activeRowRef.current;
    if (expanded && activeIndex >= 0 && steps.length > maxVisible && row && typeof row.scrollIntoView === "function") {
      row.scrollIntoView({ block: "nearest" });
    }
  }, [expanded, activeIndex, steps.length, maxVisible, snapshot.updated_at]);

  if (steps.length === 0) return null;

  const scrollable = steps.length > maxVisible;
  const maxHeightCss = `${maxVisible * ROW_HEIGHT_REM}rem`;

  const list = (
    <ol
      data-testid="agent-steps-list"
      data-scrollable={scrollable ? "true" : "false"}
      className="divide-y divide-border/40 px-3 py-1.5"
    >
      {steps.map((step, index) => (
        <li
          key={`${index}:${step.title}`}
          ref={index === activeIndex ? activeRowRef : undefined}
          data-step-status={step.status}
          className={cn("min-h-7 items-center gap-2 py-1 text-[13px] leading-[18px]", FLEX)}
        >
          <StepStatusIcon status={step.status} />
          <span
            className={cn(
              "truncate",
              FLEX_1,
              MIN_W_0,
              step.status === "in_progress" && "font-medium text-foreground",
              step.status === "paused" && "text-foreground",
              step.status === "done" && "text-muted-foreground",
              step.status === "pending" && "text-foreground/80",
              step.status === "skipped" && "text-muted-foreground/70 line-through",
            )}
          >
            {step.title}
          </span>
        </li>
      ))}
    </ol>
  );

  return (
    <div data-testid="dock-panel-steps">
      {goal !== null && (
        <p
          data-testid="agent-steps-goal"
          className="border-b border-border/40 px-3 py-1.5 text-xs font-medium leading-snug whitespace-normal break-words text-foreground"
        >
          {goal}
        </p>
      )}
      {scrollable ? (
        <ScrollArea
          viewportTestId="agent-steps-viewport"
          viewportClassName="max-h-[var(--agent-steps-max-height)] overscroll-y-contain"
          style={Object.fromEntries([["--agent-steps-max-height", maxHeightCss]])}
        >
          {list}
        </ScrollArea>
      ) : list}
    </div>
  );
}

function DockSectionHeader({ title, count }: { title: string; count: number }) {
  return (
    <div className={cn("items-center justify-between gap-2 px-3 pt-2 pb-1 text-xs font-medium text-muted-foreground", FLEX)}>
      <span>{title}</span>
      <span className="tabular-nums">{count}</span>
    </div>
  );
}

export function RunningDockPanel({
  shells,
  descendants,
  onSelectAgent,
}: {
  shells: readonly LiveShell[];
  descendants: readonly DockDescendant[];
  onSelectAgent?: (agent: AgentUuid) => void;
}) {
  const now = useNow(1_000, useWallNow());
  if (shells.length === 0 && descendants.length === 0) return null;

  return (
    <ScrollArea viewportClassName={DOCK_BODY_MAX_HEIGHT_CLASS}>
      <div data-testid="dock-panel-running" className="divide-y divide-border/40">
        {shells.length > 0 && (
          <section aria-label="Background shells">
            <DockSectionHeader title="Background shells" count={shells.length} />
            <ul className="divide-y divide-border/40 px-3 py-1.5">
              {shells.map((task) => {
                const command = task.label ?? "(unnamed)";
                const openedAt = task.started_at ? Date.parse(task.started_at) : NaN;
                const duration = Number.isFinite(openedAt)
                  ? Math.max(0, Math.floor((now.getTime() - openedAt) / 1000))
                  : task.uptime_seconds;
                return (
                  <li
                    key={task.task_id}
                    title={command}
                    className={cn("min-h-7 items-center gap-2 py-1 text-[13px] leading-[18px]", FLEX)}
                  >
                    <span className={cn("truncate font-mono text-xs text-foreground", FLEX_1, MIN_W_0)}>
                      {command}
                    </span>
                    {duration != null && (
                      <span className="shrink-0 font-mono text-xs tabular-nums text-muted-foreground">
                        {formatUptime(duration)}
                      </span>
                    )}
                  </li>
                );
              })}
            </ul>
          </section>
        )}
        {descendants.length > 0 && (
          <section aria-label="Descendants">
            <DockSectionHeader title="Descendants" count={descendants.length} />
            <ul className="divide-y divide-border/40 px-3 py-1.5">
              {descendants.map((item) => {
                const displayName = item.label || "(unnamed)";
                const hoverDetails = [
                  item.alias != null ? `#${item.alias}` : null,
                  item.label || null,
                  item.liveness ?? null,
                  item.harness ? harnessDisplayName(item.harness) : null,
                  item.node ?? null,
                ].filter(Boolean).join(" · ");
                const content = (
                  <>
                    <Bot aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
                    {item.alias != null && (
                      <span className="shrink-0 font-mono text-xs tabular-nums text-muted-foreground">
                        {`#${item.alias}`}
                      </span>
                    )}
                    <span className={cn("truncate text-foreground", FLEX_1, MIN_W_0)}>
                      {displayName}
                    </span>
                  </>
                );
                const targetAgent = item.agent;
                return (
                  <li key={item.key} title={hoverDetails} className="min-h-7">
                    {targetAgent && onSelectAgent ? (
                      <button
                        type="button"
                        onClick={() => onSelectAgent(targetAgent)}
                        className={cn(
                          "min-h-7 w-full cursor-pointer items-center gap-2 rounded-sm py-1 text-left text-[13px] leading-[18px] hover:bg-accent/60",
                          FLEX,
                        )}
                      >
                        {content}
                      </button>
                    ) : (
                      <div className={cn("min-h-7 items-center gap-2 py-1 text-[13px] leading-[18px]", FLEX)}>
                        {content}
                      </div>
                    )}
                  </li>
                );
              })}
            </ul>
          </section>
        )}
      </div>
    </ScrollArea>
  );
}

function PendingQuoteLine({ quote }: { quote: ChatQuote }) {
  return (
    <div data-testid="pending-quote" data-quote-exclude className="text-[11px] text-muted-foreground">
      <div className="truncate">{`↳ Quoted ${quote.author}:`}</div>
      <div className="text-foreground/60"><QuotePreview text={quote.text} /></div>
    </div>
  );
}

export function PendingDockPanel({
  items,
  host,
}: {
  items: readonly PendingChatMessage[];
  host?: AttachmentReader;
}) {
  if (items.length === 0) return null;

  return (
    <ScrollArea viewportClassName={DOCK_BODY_MAX_HEIGHT_CLASS}>
      <ul data-testid="dock-panel-pending" className="divide-y divide-border/40 px-3 py-1.5">
        {items.map((it, index) => {
          const files = it.files ?? [];
          const prevHasFiles = index > 0 && Boolean(items[index - 1]?.files?.length);
          // The stored body of an attachments-only message is empty or a placeholder.
          const hideText =
            !it.content ||
            (files.length > 0 && it.content === "[image]") ||
            ((files.length > 0 || prevHasFiles) && it.content === "[files]");
          return (
            <li key={it.id} className={cn("min-h-7 justify-center gap-1 py-1 text-[13px] leading-[18px]", FLEX, FLEX_COL, MIN_W_0)}>
              {it.quote ? <PendingQuoteLine quote={it.quote} /> : null}
              {hideText ? null : <span data-testid="pending-text" className="truncate text-foreground">{it.content}</span>}
              {files.length > 0 ? (
                <div data-testid="pending-attachments" className={cn("flex-wrap items-center gap-1.5", FLEX, MIN_W_0)}>
                  {files.map((file, idx) => (
                    <MessageAttachment key={`${idx}:${file.url}`} file={file} host={host} compact />
                  ))}
                </div>
              ) : null}
            </li>
          );
        })}
      </ul>
    </ScrollArea>
  );
}
