"use client";

import { Bot, ChevronDown, ChevronRight, ExternalLink, ListTodo, SquareTerminal } from "lucide-react";
import { useTranslations } from "next-intl";
import Link from "next/link";
import { useId, useState } from "react";

import { Section } from "@/components/inspector/inspector-section";
import type { AgentInspectLive, BackgroundTask } from "@/lib/contracts/types";
import { useNow } from "@/lib/format/now/use-now";
import { formatUptime } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { harnessLabel } from "@/lib/harness/harness";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import { useWallNow } from "@/lib/transport/transport-context";

import { MeivaWorkerRow } from "./meiva-worker-row";
import { BackgroundTaskDetails } from "./background-task-details";

const STATUS_LABEL = {
  running: "taskRunning",
  waiting: "taskWaiting",
  completed: "taskCompleted",
  failed: "taskFailed",
  cancelled: "taskCancelled",
  unknown: "taskUnknown",
} as const;

export function BackgroundTasksSection({ inspect, onWorkerNavigate }: {
  inspect: AgentInspectLive;
  onWorkerNavigate?: () => void;
}) {
  const t = useTranslations("inspector");
  const [selected, setSelected] = useState<string>();
  const now = useNow(1_000, useWallNow());
  const { background_work: work } = inspect;
  const shellsAvailable = work?.shells_available ?? inspect.shells_available === true;
  const tasks: BackgroundTask[] = work?.tasks ?? (shellsAvailable ? inspect.shells.map((shell) => {
    const inspectable = Number.isSafeInteger(shell.id) && shell.id >= 0;
    return {
      task_id: `shell:${shell.id}`,
      kind: "shell",
      status: "running",
      label: shell.name ?? null,
      started_at: shell.created_at,
      uptime_seconds: shell.uptime_seconds,
      inspectable,
      shell_session_id: inspectable ? shell.id : undefined,
    };
  }) : []);
  if (selected !== undefined && !tasks.some((task) => task.task_id === selected)) {
    setSelected(undefined);
  }
  const subagentProbeFailed = work?.subagents_state === "offline";
  const workers = work?.meiva_workers ?? [];
  const activeWorkers = workers.filter((worker) => worker.active)
    .sort((a, b) => Number(b.status === "running") - Number(a.status === "running"));
  const idleWorkers = workers.filter((worker) => !worker.active);
  const shells = tasks.filter((task) => task.kind === "shell");
  const cliSubagents = tasks.filter((task) => task.kind === "subagent");
  const renderTask = (task: BackgroundTask) => (
    <BackgroundTaskRow
      key={task.task_id}
      agentId={inspect.agent_id}
      task={task}
      open={selected === task.task_id}
      legacyShell={!work}
      onToggle={() => setSelected(selected === task.task_id ? undefined : task.task_id)}
    />
  );

  return (
    <Section icon={<ListTodo className="size-3" aria-hidden />} title={t("sectionBackgroundTasks")}>
      {tasks.length === 0 && workers.length === 0 && shellsAvailable && !subagentProbeFailed && (
        <p className="text-muted-foreground">{t("noBackgroundTasks")}</p>
      )}
      {(workers.length > 0 || cliSubagents.length > 0 || subagentProbeFailed) && (
        <div data-inspector-section="subagents" role="group" aria-label={t("backgroundSubagents")} tabIndex={-1} className="space-y-1 rounded-sm">
          <h3 className="font-medium text-muted-foreground">{t("backgroundSubagents")}</h3>
          {(activeWorkers.length > 0 || cliSubagents.length > 0) && (
            <ul className="space-y-1">
              {activeWorkers.map((worker) => <MeivaWorkerRow key={worker.id} worker={worker} now={now} onNavigate={onWorkerNavigate} />)}
              {cliSubagents.map(renderTask)}
            </ul>
          )}
          {idleWorkers.length > 0 && (
            <details className="rounded border border-border">
              <summary className="cursor-pointer px-2 py-1 text-muted-foreground hover:text-foreground">
                {t("recentIdleWorkers", { count: idleWorkers.length })}
              </summary>
              <ul className="space-y-1 px-1 pb-1">
                {idleWorkers.map((worker) => <MeivaWorkerRow key={worker.id} worker={worker} now={now} onNavigate={onWorkerNavigate} />)}
              </ul>
            </details>
          )}
          {subagentProbeFailed && <p className="text-muted-foreground">{t("subagentTasksUnavailable")}</p>}
        </div>
      )}
      {(shells.length > 0 || !shellsAvailable) && (
        <div data-inspector-section="shells" role="group" aria-label={t("backgroundShells")} tabIndex={-1} className="space-y-1 rounded-sm">
          <h3 className="font-medium text-muted-foreground">{t("backgroundShells")}</h3>
          {shells.length > 0 && <ul className="space-y-1">{shells.map(renderTask)}</ul>}
          {!shellsAvailable && <p className="text-muted-foreground">{t("shellTasksUnavailable")}</p>}
        </div>
      )}
    </Section>
  );
}

function BackgroundTaskRow({
  agentId, task, open, legacyShell, onToggle,
}: {
  agentId: number;
  task: BackgroundTask;
  open: boolean;
  legacyShell: boolean;
  onToggle: () => void;
}) {
  const t = useTranslations("inspector");
  const panelId = useId();
  const now = useNow(1_000, useWallNow());
  const Icon = task.kind === "shell" ? SquareTerminal : Bot;
  const openedAt = task.started_at ? Date.parse(task.started_at) : NaN;
  const duration = task.kind === "shell" && Number.isFinite(openedAt)
    ? Math.max(0, Math.floor((now.getTime() - openedAt) / 1000))
    : task.uptime_seconds;
  const kind = t(task.kind === "shell" ? "taskShell" : "taskCliSubagent");
  const shellSessionId = task.kind === "shell" ? task.shell_session_id : undefined;
  const rowStyle = cn(FLEX, MIN_W_0, "w-full items-center gap-2 rounded px-2.5 py-2 text-left");
  const content = (
    <>
      <Icon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
      <span className={cn(MIN_W_0, FLEX_1)}>
        <span className="block break-words text-xs font-medium">{task.label ?? t("unnamed")}</span>
        <span className="block text-[10.5px] text-muted-foreground">
          {kind}
          {shellSessionId != null && ` · #${shellSessionId}`}
          {task.harness && ` · ${harnessLabel(task.harness)}`}
        </span>
      </span>
      <span className="shrink-0 text-right text-[10.5px] text-muted-foreground">
        <span className="block">{t(STATUS_LABEL[task.status])}</span>
        {duration != null && <span className="font-mono tabular-nums">{formatUptime(duration)}</span>}
      </span>
    </>
  );
  return (
    <li className={cn("rounded-md border border-border bg-sidebar-accent/40", open && "bg-sidebar-accent/65")}>
      <div className={cn(FLEX, "items-center")}>
        {task.inspectable ? (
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
        ) : <div className={rowStyle}>{content}</div>}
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
      {open && (
        <BackgroundTaskDetails
          id={panelId}
          agentId={agentId}
          task={task}
          legacyShellSessionId={legacyShell ? task.shell_session_id ?? undefined : undefined}
        />
      )}
    </li>
  );
}
