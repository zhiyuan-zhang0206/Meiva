"use client";

import { CheckCircle2, Circle, CirclePause, MinusCircle } from "lucide-react";
import { useEffect, useRef } from "react";

import { QuotePreview } from "../quote-preview";
import { MessageAttachment, type AttachmentReader } from "@/components/content/attachments";
import { ScrollArea } from "@/components/ui/scroll-area";
import { WorkingRing } from "@/components/ui/working-ring";
import { DescendantTree } from "@/components/agents/descendant-tree";
import { descendantName, ownedBy, type DescendantNode } from "@/lib/agents/descendants";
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
import { FLEX, FLEX_1, FLEX_COL, MIN_W_0 } from "@/lib/layout/layout";
import { useWallNow } from "@/lib/transport/transport-context";

const DEFAULT_MAX_VISIBLE_ITEMS = 6;
const ROW_HEIGHT_REM = 2.0;
const DOCK_BODY_MAX_HEIGHT_CLASS = "max-h-[min(16rem,45dvh)] overscroll-y-contain";

/** A sent message keeps one name from the click until a turn reads it. */
export function pendingKey(item: PendingChatMessage): string {
  return item.browser_send_id ?? String(item.id);
}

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
  descendantCount,
  onSelectAgent,
}: {
  shells: readonly LiveShell[];
  descendants: readonly DescendantNode[];
  descendantCount: number;
  onSelectAgent?: (agent: AgentUuid) => void;
}) {
  const now = useNow(1_000, useWallNow());
  const below = ownedBy(descendants, (node) => node.shells);
  const shellCount = shells.length + below.reduce((sum, group) => sum + group.items.length, 0);
  if (shellCount === 0 && descendantCount === 0) return null;

  const shellList = (owned: readonly LiveShell[]) => (
    <ul className="px-3">
      {owned.map((task) => {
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
  );

  return (
    <ScrollArea viewportClassName={DOCK_BODY_MAX_HEIGHT_CLASS}>
      <div data-testid="dock-panel-running" className="divide-y divide-border/40">
        {shellCount > 0 && (
          <section aria-label="Background shells" className="pb-1">
            <DockSectionHeader title="Background shells" count={shellCount} />
            {shells.length > 0 && shellList(shells)}
            {below.map(({ owner, items }) => (
              <div key={owner.key} role="group" aria-label={descendantName(owner)}>
                <p className="truncate px-3 pt-1 text-[11px] text-muted-foreground">{descendantName(owner)}</p>
                {shellList(items)}
              </div>
            ))}
          </section>
        )}
        {descendantCount > 0 && (
          <section aria-label="Descendants" className="pb-1">
            <DockSectionHeader title="Descendants" count={descendantCount} />
            {/* The tree's names and right column line up with the headers above. */}
            <div className="px-0.5">
              <DescendantTree nodes={descendants} total={descendantCount} onSelect={onSelectAgent} />
            </div>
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
            <li key={pendingKey(it)} className={cn("min-h-7 justify-center gap-1 py-1 text-[13px] leading-[18px]", FLEX, FLEX_COL, MIN_W_0)}>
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
