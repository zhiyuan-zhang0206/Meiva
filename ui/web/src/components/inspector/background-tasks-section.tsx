"use client";

import { ChevronDown, ChevronRight, ExternalLink, SquareTerminal } from "lucide-react";
import { useTranslations } from "next-intl";
import Link from "next/link";
import { useId, useState } from "react";

import { AGENT_ACTIVITIES } from "@/components/agents/row-activity";
import { Section } from "@/components/inspector/inspector-section";
import { useSyncedShimmer } from "@/components/ui/use-synced-shimmer";
import type { AgentInspectLive, BackgroundTask } from "@/lib/contracts/types";
import { useNow } from "@/lib/format/now/use-now";
import { formatUptime } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { harnessLabel } from "@/lib/harness/harness";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import { useWallNow } from "@/lib/transport/transport-context";

import { MeivaWorkerRow } from "./meiva-worker-row";
import { BackgroundTaskDetails } from "./background-task-details";

export function SubagentsSection({ inspect, onWorkerNavigate }: {
  inspect: AgentInspectLive;
  onWorkerNavigate?: () => void;
}) {
  const t = useTranslations("inspector");
  const now = useNow(1_000, useWallNow());
  const workers = (inspect.background_work.meiva_workers ?? [])
    .toSorted((a, b) => Number(b.status === "running") - Number(a.status === "running"));
  if (workers.length === 0) return null;
  const { Icon, section, title } = AGENT_ACTIVITIES.subagents;
  return (
    <Section icon={<Icon className="size-3" aria-hidden />} title={t(title)} focusTarget={section} badge={String(workers.length)}>
      <ul className="space-y-1">
        {workers.map((worker, index) => (
          <MeivaWorkerRow
            key={worker.source === "harness" ? `harness:${worker.external_id ?? index}` : `platform:${worker.id ?? index}`}
            worker={worker}
            now={now}
            onNavigate={onWorkerNavigate}
          />
        ))}
      </ul>
    </Section>
  );
}

export function ShellsSection({ inspect }: { inspect: AgentInspectLive }) {
  const t = useTranslations("inspector");
  const [selected, setSelected] = useState<string>();
  const { tasks: shells, shells_available } = inspect.background_work;
  const unavailable = !shells_available;
  if (selected !== undefined && !shells.some((task) => task.task_id === selected)) setSelected(undefined);
  if (shells.length === 0 && !unavailable) return null;
  const { Icon, section, title } = AGENT_ACTIVITIES.shells;
  return (
    <Section icon={<Icon className="size-3" aria-hidden />} title={t(title)} focusTarget={section} badge={String(shells.length)}>
      {shells.length > 0 && (
        <ul className="space-y-1">
          {shells.map((task) => (
            <BackgroundTaskRow
              key={task.task_id}
              agentId={inspect.agent_id}
              task={task}
              open={selected === task.task_id}
              onToggle={() => setSelected(selected === task.task_id ? undefined : task.task_id)}
            />
          ))}
        </ul>
      )}
      {unavailable && <p className="text-muted-foreground">{t("shellTasksUnavailable")}</p>}
    </Section>
  );
}

function BackgroundTaskRow({
  agentId, task, open, onToggle,
}: {
  agentId: number;
  task: BackgroundTask;
  open: boolean;
  onToggle: () => void;
}) {
  const t = useTranslations("inspector");
  const panelId = useId();
  const now = useNow(1_000, useWallNow());
  const titleRef = useSyncedShimmer(true);
  const openedAt = task.started_at ? Date.parse(task.started_at) : NaN;
  const duration = Number.isFinite(openedAt)
    ? Math.max(0, Math.floor((now.getTime() - openedAt) / 1000))
    : task.uptime_seconds;
  const isHarness = task.source === "harness";
  const kind = t("taskShell");
  const shellSessionId = isHarness ? null : task.shell_session_id;
  const harnessName = task.harness ? harnessLabel(task.harness) : t("sourceHarness");
  const subtitle = isHarness
    ? `${kind} · ${harnessName}`
    : `${kind}${shellSessionId != null ? ` · #${shellSessionId}` : ""}`;
  const tooltip = isHarness
    ? `${task.label ?? t("unnamed")} · ${t("harnessSessionScope", { harness: harnessName })}`
    : undefined;
  const rowStyle = cn(FLEX, MIN_W_0, "w-full items-center gap-2 rounded px-2.5 py-2 text-left");
  const content = (
    <>
      <SquareTerminal className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
      <span className={cn(MIN_W_0, FLEX_1)}>
        <span
          ref={titleRef}
          className="block break-words text-xs font-medium agent-title-working"
        >
          {task.label ?? t("unnamed")}
        </span>
        <span className="block text-[10.5px] text-muted-foreground">
          {subtitle}
        </span>
      </span>
      <span className="shrink-0 text-right text-[10.5px] text-muted-foreground">
        <span className="block">{t("taskRunning")}</span>
        {duration != null && <span className="font-mono tabular-nums">{formatUptime(duration)}</span>}
      </span>
    </>
  );
  return (
    <li className={cn("rounded-md border border-border bg-sidebar-accent/40", open && "bg-sidebar-accent/65")}>
      <div className={cn(FLEX, "items-center")}>
        {!isHarness && task.inspectable ? (
          <button
            type="button"
            className={cn(rowStyle, "hover:bg-sidebar-accent focus-visible:outline-ring")}
            aria-expanded={open}
            aria-controls={open ? panelId : undefined}
            onClick={onToggle}
          >
            {content}
            {open ? <ChevronDown className="size-3 shrink-0" aria-hidden /> : <ChevronRight className="size-3 shrink-0" aria-hidden />}
          </button>
        ) : <div className={rowStyle} title={tooltip}>{content}</div>}
        {shellSessionId != null && (
          <Link
            prefetch={false}
            href={`/shell/${agentId}/${shellSessionId}`}
            aria-label={t("openShellMonitor", { id: shellSessionId })}
            title={t("openShellMonitor", { id: shellSessionId })}
            className="mr-1 grid size-8 shrink-0 place-items-center rounded text-muted-foreground hover:bg-sidebar-accent hover:text-foreground focus-visible:outline-ring"
          >
            <ExternalLink className="size-3.5" aria-hidden />
          </Link>
        )}
      </div>
      {!isHarness && open && (
        <BackgroundTaskDetails
          id={panelId}
          agentId={agentId}
          task={task}
        />
      )}
    </li>
  );
}
