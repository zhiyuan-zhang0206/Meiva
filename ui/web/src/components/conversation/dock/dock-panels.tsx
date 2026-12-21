"use client";

import { Bot, CheckCircle2, Circle, CircleDot, Clock, FileText, MinusCircle, SquareTerminal } from "lucide-react";
import { useEffect, useRef } from "react";

import { QuotePreview } from "../quote-preview";
import { ScrollArea } from "@/components/ui/scroll-area";
import type { DockDescendant } from "@/lib/agents/live-tree";
import { useHostFileUrl } from "@/lib/context/host-file-url";
import type {
  AgentStepsSnapshot,
  AgentUuid,
  ChatQuote,
  InspectorScheduleInfo,
  LiveShell,
  PendingChatMessage,
  StepItem,
} from "@/lib/contracts/types";
import { useNow } from "@/lib/format/now/use-now";
import { formatScheduleFrequency, scheduleTriggerLabel } from "@/lib/format/schedule";
import { formatRelative, formatUptime } from "@/lib/format/time";
import { useTimeFormat } from "@/lib/format/use-time-format";
import { cn, formatFileSize, isRasterImageType } from "@/lib/format/utils";
import { harnessDisplayName, harnessLabel } from "@/lib/harness/harness";
import { FLEX, FLEX_1, FLEX_COL, MIN_W_0 } from "@/lib/layout/layout";
import { useWallNow } from "@/lib/transport/transport-context";

const DEFAULT_MAX_VISIBLE_ITEMS = 6;
const ROW_HEIGHT_REM = 2.0;
const DOCK_BODY_MAX_HEIGHT_CLASS = "max-h-[min(16rem,45dvh)] overscroll-y-contain";

export interface AttachmentReader {
  readonly agent: string;
  readonly readAttachment?: (id: string, signal: AbortSignal) => Promise<Blob>;
}

export function userPending(items: readonly PendingChatMessage[]): PendingChatMessage[] {
  return items.filter((it) => it.sender === "user" || Boolean(it.files?.length));
}

function StepStatusIcon({ status }: { status: StepItem["status"] }) {
  switch (status) {
    case "done":
      return <CheckCircle2 aria-hidden className="size-3.5 shrink-0 text-muted-foreground/70" />;
    case "in_progress":
      return <CircleDot aria-hidden className="size-3.5 shrink-0 text-foreground" />;
    case "skipped":
      return <MinusCircle aria-hidden className="size-3.5 shrink-0 text-muted-foreground/50" />;
    case "pending":
      return <Circle aria-hidden className="size-3.5 shrink-0 text-muted-foreground/50" />;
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
  const activeIndex = steps.findIndex((step) => step.status === "in_progress");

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
                    <SquareTerminal aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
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

export function SchedulesDockPanel({
  schedules,
}: {
  schedules: readonly InspectorScheduleInfo[];
}) {
  const now = useNow(1_000, useWallNow());
  const { formatAbsolute } = useTimeFormat();
  if (schedules.length === 0) return null;

  return (
    <ScrollArea viewportClassName={DOCK_BODY_MAX_HEIGHT_CLASS}>
      <ul data-testid="dock-panel-schedules" className="divide-y divide-border/40 px-3 py-1.5">
        {schedules.map((schedule, index) => {
          const next = schedule.enabled ? schedule.next_launch_at : null;
          const rightLabel = !schedule.enabled ? "Paused" : formatScheduleFrequency(schedule);
          const harnessName = schedule.harness ? harnessLabel(schedule.harness) : null;
          const tooltip = [
            schedule.name,
            scheduleTriggerLabel(schedule),
            schedule.status,
            harnessName,
            schedule.machine,
          ].filter(Boolean).join(" · ");
          return (
            <li
              key={schedule.source === "harness" ? `harness:${schedule.external_id ?? index}` : `platform:${schedule.id ?? index}`}
              title={tooltip}
              className={cn("min-h-7 items-center gap-2 py-1 text-[13px] leading-[18px]", FLEX)}
            >
              <Clock aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
              <span className={cn("truncate text-foreground", FLEX_1, MIN_W_0)}>
                {schedule.name}
              </span>
              <span className="ml-auto shrink-0 text-xs tabular-nums text-muted-foreground">
                {schedule.status === "error" ? "error" : rightLabel}
                {next && (
                  <>
                    {" · "}
                    <time dateTime={next} title={formatAbsolute(next)}>
                      {formatRelative(next, now)}
                    </time>
                  </>
                )}
              </span>
            </li>
          );
        })}
      </ul>
    </ScrollArea>
  );
}

function PendingHostImage({ host, id, alt }: { host: AttachmentReader; id: string; alt: string }) {
  const read = host.readAttachment;
  const { url } = useHostFileUrl(host.agent, id, read ? (signal) => read(id, signal) : undefined);
  if (url === null) return null;
  return <picture><img src={url} alt={alt} className="h-10 w-10 rounded border border-border object-cover" /></picture>;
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
  const hostPrefix = host && `host-attachment:${host.agent}:`;

  return (
    <ScrollArea viewportClassName={DOCK_BODY_MAX_HEIGHT_CLASS}>
      <ul data-testid="dock-panel-pending" className="divide-y divide-border/40 px-3 py-1.5">
        {items.map((it, index) => {
          const prevHasFiles = index > 0 && Boolean(items[index - 1]?.files?.length);
          const hostImages = hostPrefix ? (it.files ?? []).filter((file) =>
            file.url.startsWith(hostPrefix) && isRasterImageType(file.content_type) &&
            file.size <= 8 * 1024 * 1024,
          ) : [];
          const hideText =
            (hostImages.length > 0 && it.content === "[image]") ||
            ((Boolean(it.files?.length) || prevHasFiles) && it.content === "[files]");
          const rowContent = (
            <div className={cn("items-center gap-1.5", FLEX, MIN_W_0)}>
              {hideText ? null : <span className="truncate text-foreground">{it.content}</span>}
              {it.files?.length ? (
                <span className={cn("flex-wrap gap-1", FLEX, MIN_W_0)}>
                  {it.files.map((f, idx) => (
                    <span
                      key={`${idx}:${f.url}`}
                      data-testid="pending-file-chip"
                      className={cn(
                        "items-center gap-1 rounded border border-border bg-muted/40 px-1.5 py-0.5 font-mono text-[11px]",
                        FLEX,
                      )}
                    >
                      <FileText aria-hidden className="size-3 shrink-0" />
                      <span className="max-w-32 truncate">{f.name}</span>
                      <span className="text-[10px] text-muted-foreground">
                        {formatFileSize(f.size)}
                      </span>
                    </span>
                  ))}
                </span>
              ) : null}
              {host && hostPrefix && hostImages.length > 0 ? (
                <span className={cn("shrink-0 gap-1", FLEX)}>
                  {hostImages.map((file) => (
                    <PendingHostImage key={file.url} host={host} id={file.url.slice(hostPrefix.length)} alt={"pending image"} />
                  ))}
                </span>
              ) : null}
            </div>
          );
          if (!it.quote) {
            return (
              <li key={it.id} className={cn("min-h-7 items-center gap-2 py-1 text-[13px] leading-[18px]", FLEX, MIN_W_0)}>
                {rowContent}
              </li>
            );
          }
          return (
            <li key={it.id} className={cn("min-h-7 gap-0.5 py-1 text-[13px] leading-[18px]", FLEX, FLEX_COL, MIN_W_0)}>
              <PendingQuoteLine quote={it.quote} />
              {rowContent}
            </li>
          );
        })}
      </ul>
    </ScrollArea>
  );
}
