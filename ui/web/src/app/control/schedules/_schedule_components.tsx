"use client";

import { useQuery } from "@tanstack/react-query";
import { ChevronDown, ChevronRight, Play, Trash2 } from "lucide-react";
import { useTranslations } from "next-intl";
import { useEffect, useRef } from "react";

import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Switch } from "@/components/ui/switch";
import { TableCell, TableRow } from "@/components/ui/table";
import { useBrowser } from "@/lib/browser/browser-provider";
import type { NodeScheduleTarget, ScheduleSummary } from "@/lib/contracts/types";
import { useWallDate } from "@/lib/format/now/use-wall-date";
import { formatRelative } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import { useApi } from "@/lib/transport/transport-context";

import { useSectionVisible } from "../visibility";

export function scheduleRowKey(
  schedule: Pick<ScheduleSummary, "id" | "schedule_key" | "host" | "scope" | "scope_agent">,
): string {
  if (schedule.schedule_key !== undefined) return schedule.schedule_key;
  if (schedule.host !== undefined && schedule.scope !== undefined) {
    return `${schedule.host}:${schedule.scope}:${schedule.scope_agent ?? ""}:${schedule.id}`;
  }
  return String(schedule.id);
}

export function nodeScheduleTarget(schedule: ScheduleSummary): NodeScheduleTarget | null {
  if (schedule.host === undefined || schedule.scope === undefined) return null;
  return {
    host: schedule.host,
    scope: schedule.scope,
    id: schedule.id,
    scope_agent: schedule.scope_agent ?? null,
  };
}

function schedulePresentation(schedule: ScheduleSummary) {
  if (!schedule.enabled) {
    return { label: "pausedState", tone: "bg-muted text-muted-foreground" } as const;
  }
  if (schedule.placement_status !== "ok") {
    return { label: "hostOfflineState", tone: "bg-destructive/10 text-destructive" } as const;
  }
  return { label: "enabledState", tone: "bg-blue-500/10 text-blue-700 dark:text-blue-300" } as const;
}

function scheduleScopeLabel(
  schedule: ScheduleSummary,
  t: ReturnType<typeof useTranslations<"schedules">>,
): string {
  if (schedule.owner_agent_id != null) {
    return t("scopeAgentId", { id: schedule.owner_agent_id });
  }
  if (schedule.owner_plugin != null) {
    return t("scopePlugin", { plugin: schedule.owner_plugin });
  }
  if (schedule.managed) {
    return t("scopeBuiltin");
  }
  return t("scopeCluster");
}

export function ScheduleRow({
  schedule,
  highlighted = false,
  expanded,
  onExpand,
  onToggle,
  onRunNow,
  onDelete,
  pending,
}: {
  schedule: ScheduleSummary;
  highlighted?: boolean;
  expanded: boolean;
  onExpand: () => void;
  onToggle: () => void;
  onRunNow: () => void;
  onDelete: () => void;
  pending: boolean;
}) {
  const t = useTranslations("schedules");
  const now = useWallDate();
  const { view } = useBrowser();
  const rowRef = useRef<HTMLTableRowElement>(null);
  const presentation = schedulePresentation(schedule);
  const scopeLabel = scheduleScopeLabel(schedule, t);

  useEffect(() => {
    if (highlighted && rowRef.current !== null) {
      view.scrollIntoView(rowRef.current, "center");
    }
  }, [highlighted, view]);

  return (
    <>
      <TableRow
        ref={rowRef}
        data-highlighted={highlighted ? "true" : undefined}
        className={highlighted ? "bg-accent/50" : undefined}
      >
        <TableCell className="pr-0">
          <button
            type="button"
            onClick={onExpand}
            className="text-muted-foreground hover:text-foreground"
            aria-label={expanded ? "Collapse" : "Expand"}
          >
            {expanded ? <ChevronDown className="size-4" /> : <ChevronRight className="size-4" />}
          </button>
        </TableCell>
        <TableCell className="font-mono text-xs text-muted-foreground whitespace-nowrap">
          #{schedule.id}
        </TableCell>
        <TableCell>
          <span
            className={cn("inline-flex whitespace-nowrap rounded-full px-2.5 py-1 text-xs font-medium", presentation.tone)}
            title={schedule.enabled && schedule.placement_status !== "ok" ? (schedule.placement_reason ?? undefined) : undefined}
          >
            {pending ? t("updatingState") : t(presentation.label)}
          </span>
        </TableCell>
        <TableCell className="text-sm font-medium">
          <div className={cn("items-center gap-1.5 flex-wrap", FLEX)}>
            <span>{schedule.name}</span>
            <span className="inline-flex whitespace-nowrap rounded bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground">
              {scopeLabel}
            </span>
            {schedule.host !== undefined && (
              <span className="inline-flex whitespace-nowrap rounded border border-border px-1.5 py-0.5 text-[10px] font-mono text-muted-foreground">
                {schedule.host}
              </span>
            )}
          </div>
        </TableCell>
        <TableCell className="text-xs text-muted-foreground whitespace-nowrap">
          {schedule.trigger_kind}
        </TableCell>
        <TableCell className="whitespace-nowrap text-xs text-muted-foreground">
          {schedule.next_launch_at ? formatRelative(schedule.next_launch_at, now, { capitalize: true }) : "—"}
        </TableCell>
        <TableCell
          className="text-xs max-w-[280px] truncate text-muted-foreground"
          title={schedule.description ?? undefined}
        >
          {schedule.description ?? "—"}
        </TableCell>
        <TableCell>
          <div className={cn("items-center gap-1.5", FLEX)}>
            <Switch
              tone="neutral"
              checked={schedule.enabled}
              disabled={pending}
              aria-label={
                schedule.enabled
                  ? t("disableSchedule", { name: schedule.name })
                  : t("enableSchedule", { name: schedule.name })
              }
              onCheckedChange={() => onToggle()}
            />
            <IconButton
              label={t("runNow")}
              disabled={pending || !schedule.enabled}
              onClick={onRunNow}
              icon={<Play className="size-3.5" />}
            />
            {!schedule.managed && (
              <IconButton
                label={t("delete")}
                disabled={pending}
                onClick={onDelete}
                icon={<Trash2 className="size-3.5" />}
              />
            )}
          </div>
        </TableCell>
      </TableRow>
      {expanded && (
        <TableRow>
          <TableCell colSpan={8} className="bg-muted/30">
            <ScheduleDetail schedule={schedule} />
          </TableCell>
        </TableRow>
      )}
    </>
  );
}

function ScheduleDetail({ schedule }: { schedule: ScheduleSummary }) {
  const client = useApi();
  const t = useTranslations("schedules");
  const now = useWallDate();
  const visible = useSectionVisible();
  const rowKey = scheduleRowKey(schedule);
  const target = nodeScheduleTarget(schedule);
  const logs = useQuery({
    queryKey: ["schedule-logs", rowKey],
    queryFn: ({ signal }) =>
      client.nodeSchedules && target !== null
        ? client.nodeSchedules.logs(target, 200, signal)
        : client.scheduleLogs(schedule.id),
    refetchInterval: 15_000,
    enabled: visible,
    staleTime: 0,
  });
  const runs = useQuery({
    queryKey: ["schedule-runs", rowKey],
    queryFn: ({ signal }) =>
      client.nodeSchedules && target !== null
        ? client.nodeSchedules.runs(target, 50, signal)
        : client.scheduleRuns(schedule.id),
    enabled: visible,
    staleTime: 0,
  });

  return (
    <div className="space-y-3 py-2 text-xs">
      {schedule.placement_reason && (
        <p className="text-destructive">{schedule.placement_reason}</p>
      )}
      {schedule.last_error && (
        <div>
          <div className="font-medium text-destructive">{t("lastError")}</div>
          <ScrollArea className="mt-1 rounded bg-background" viewportClassName="max-h-40" showHorizontalScrollbar>
            <pre className="w-max min-w-full p-2 font-mono text-[11px] text-destructive">
              {schedule.last_error}
            </pre>
          </ScrollArea>
        </div>
      )}
      <div>
        <div className="font-medium text-muted-foreground">
          Run history ({runs.data?.length ?? 0})
        </div>
        {runs.data && runs.data.length > 0 ? (
          <ul className="mt-1 space-y-0.5 text-muted-foreground">
            {runs.data.map((r) => (
              <li key={r.id}>
                {formatRelative(r.ran_at, now, { capitalize: true })} · {r.ok === null ? "…" : r.ok ? "✓" : "✗"}
                {r.note ? ` · ${r.note}` : ""}
              </li>
            ))}
          </ul>
        ) : (
          <p className="mt-1 text-muted-foreground/60">{t("noRuns")}</p>
        )}
      </div>
      <div>
        <div className="font-medium text-muted-foreground">
          Logs {logs.data ? `(${logs.data.source})` : ""}
        </div>
        <ScrollArea className="mt-1 rounded bg-background" viewportClassName="max-h-48" showHorizontalScrollbar>
          <pre className="w-max min-w-full p-2 font-mono text-[11px] text-muted-foreground">
            {logs.data && logs.data.lines.length > 0 ? logs.data.lines.join("\n") : "—"}
          </pre>
        </ScrollArea>
      </div>
    </div>
  );
}

function IconButton({
  label,
  onClick,
  icon,
  disabled,
}: {
  label: string;
  onClick: () => void;
  icon: React.ReactNode;
  disabled: boolean;
}) {
  return (
    <Button
      type="button"
      size="icon"
      variant="ghost"
      className="size-7 text-muted-foreground"
      onClick={onClick}
      disabled={disabled}
      aria-label={label}
      title={label}
    >
      {icon}
    </Button>
  );
}
