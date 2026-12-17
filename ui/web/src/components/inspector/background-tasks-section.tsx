"use client";

import { SquareTerminal } from "lucide-react";
import { useTranslations } from "next-intl";

import { activeLiveSubagents, AGENT_ACTIVITIES } from "@/components/agents/row-activity";
import { Section } from "@/components/inspector/inspector-section";
import { WorkingRing } from "@/components/ui/working-ring";
import type { LiveShell, LiveSubagent } from "@/lib/contracts/types";
import { useNow } from "@/lib/format/now/use-now";
import { formatUptime } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { harnessLabel } from "@/lib/harness/harness";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import { useWallNow } from "@/lib/transport/transport-context";

import { MeivaWorkerRow } from "./meiva-worker-row";

export function SubagentsSection({ workers: liveWorkers }: {
  workers?: readonly LiveSubagent[];
}) {
  const t = useTranslations("inspector");
  const now = useNow(1_000, useWallNow());
  const workers = activeLiveSubagents(liveWorkers)
    .toSorted((a, b) => Number(b.status === "running") - Number(a.status === "running"));
  if (workers.length === 0) return null;
  const { Icon, section, title } = AGENT_ACTIVITIES.subagents;
  return (
    <Section icon={<Icon className="size-3" aria-hidden />} title={t(title)} focusTarget={section} badge={String(workers.length)}>
      <ul className="space-y-1">
        {workers.map((worker, index) => (
          <MeivaWorkerRow
            key={
              worker.source === "harness"
                ? `harness:${worker.external_id ?? index}`
                : worker.agent ?? `platform:${index}`
            }
            worker={worker}
            now={now}
          />
        ))}
      </ul>
    </Section>
  );
}

export function ShellsSection({ shells }: { shells?: readonly LiveShell[] }) {
  const t = useTranslations("inspector");
  if (!shells?.length) return null;
  const { Icon, section, title } = AGENT_ACTIVITIES.shells;
  return (
    <Section icon={<Icon className="size-3" aria-hidden />} title={t(title)} focusTarget={section} badge={String(shells.length)}>
      <ul className="space-y-1">
        {shells.map((task) => <BackgroundTaskRow key={task.task_id} task={task} />)}
      </ul>
    </Section>
  );
}

function BackgroundTaskRow({ task }: { task: LiveShell }) {
  const t = useTranslations("inspector");
  const now = useNow(1_000, useWallNow());
  const openedAt = task.started_at ? Date.parse(task.started_at) : NaN;
  const duration = Number.isFinite(openedAt)
    ? Math.max(0, Math.floor((now.getTime() - openedAt) / 1000))
    : task.uptime_seconds;
  const isHarness = task.source === "harness";
  const kind = t("taskShell");
  const shellSessionId = isHarness ? null : (task.shell_session_id ?? null);
  const harnessName = task.harness ? harnessLabel(task.harness) : t("sourceHarness");
  const subtitle = isHarness
    ? `${kind} · ${harnessName}`
    : `${kind}${shellSessionId != null ? ` · #${shellSessionId}` : ""}`;
  const tooltip = isHarness
    ? `${task.label ?? t("unnamed")} · ${t("harnessSessionScope", { harness: harnessName })}`
    : undefined;
  return (
    <li className="rounded-md border border-border bg-sidebar-accent/40">
      <div className={cn(FLEX, "items-center")}>
        <div className={cn(FLEX, MIN_W_0, "w-full items-center gap-2 rounded px-2.5 py-2 text-left")} title={tooltip}>
          <SquareTerminal className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
          <span className={cn(MIN_W_0, FLEX_1)}>
            <span className="block break-words text-xs font-medium">
              {task.label ?? t("unnamed")}
            </span>
            <span className="block text-[10.5px] text-muted-foreground">
              {subtitle}
            </span>
          </span>
          <span className="shrink-0 text-right text-[10.5px] text-muted-foreground">
            <span className={cn(FLEX, "items-center justify-end gap-1")}>
              <WorkingRing className="size-3" />
              {t("taskRunning")}
            </span>
            {duration != null && <span className="font-mono tabular-nums">{formatUptime(duration)}</span>}
          </span>
        </div>
      </div>
    </li>
  );
}
