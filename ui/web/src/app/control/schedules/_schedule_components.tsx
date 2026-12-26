"use client";

import { useQuery, type UseQueryResult } from "@tanstack/react-query";
import { ChevronDown, ChevronRight, Play, RefreshCw, Trash2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { InlineError } from "@/components/ui/inline-error";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Spinner } from "@/components/ui/spinner";
import { Switch } from "@/components/ui/switch";
import { TableCell, TableRow } from "@/components/ui/table";
import type {
  NodeScheduleTarget,
  ScheduleSummary,
} from "@/lib/contracts/types";
import { useWallDate } from "@/lib/format/now/use-wall-date";
import { formatScheduleFrequency } from "@/lib/format/schedule";
import { formatRelative } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import { RETRY } from "@/lib/shared-copy";
import { useApi } from "@/lib/transport/transport-context";

import { useSectionVisible } from "../visibility";

export function nodeScheduleTarget(schedule: ScheduleSummary): NodeScheduleTarget {
  return {
    host: schedule.host,
    scope: schedule.scope,
    id: schedule.id,
    scope_agent: schedule.scope_agent,
  };
}

function schedulePresentation(schedule: ScheduleSummary) {
  switch (schedule.status) {
    case "running":
      return {
        label: "Running",
        tone: "border border-blue-500/30 bg-blue-500/15 text-blue-700 dark:text-blue-300",
      } as const;
    case "paused":
      return {
        label: "Paused",
        tone: "border border-border bg-muted text-foreground",
      } as const;
    case "scheduled":
      return {
        label: "Scheduled",
        tone: "bg-blue-500/10 text-blue-700 dark:text-blue-300",
      } as const;
    case "stopped":
      return {
        label: "Stopped",
        tone: "bg-muted text-muted-foreground",
      } as const;
    default:
      return {
        label: `Unknown (${schedule.status})`,
        tone: "border border-destructive/30 bg-destructive/10 text-destructive",
      };
  }
}

function scheduleScopeLabel(schedule: ScheduleSummary): string {
  if (schedule.scope_alias != null) {
    return `Agent #${schedule.scope_alias}`;
  }
  return "Cluster";
}

export function ScheduleRow({
  schedule,
  expanded,
  onExpand,
  onToggle,
  onRunNow,
  onDelete,
  pending,
}: {
  schedule: ScheduleSummary;
  expanded: boolean;
  onExpand: () => void;
  onToggle: () => void;
  onRunNow: () => void;
  onDelete: () => void;
  pending: boolean;
}) {
  const now = useWallDate();
  const presentation = schedulePresentation(schedule);
  const scopeLabel = scheduleScopeLabel(schedule);

  return (
    <>
      <TableRow>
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
            title={schedule.last_error ?? undefined}
          >
            {pending ? "Updating…" : presentation.label}
          </span>
        </TableCell>
        <TableCell className="text-sm font-medium">
          <div className={cn("items-center gap-1.5 flex-wrap", FLEX)}>
            <span>{schedule.name}</span>
            <span className="inline-flex whitespace-nowrap rounded bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground">
              {scopeLabel}
            </span>
            <span className="inline-flex whitespace-nowrap rounded border border-border px-1.5 py-0.5 text-[10px] font-mono text-muted-foreground">
              {schedule.host}
            </span>
          </div>
        </TableCell>
        <TableCell className="text-xs text-muted-foreground whitespace-nowrap">
          {formatScheduleFrequency(schedule)}
        </TableCell>
        <TableCell className="whitespace-nowrap text-xs text-muted-foreground">
          {schedule.status !== "paused" && schedule.next_launch_at ? formatRelative(schedule.next_launch_at, now, { capitalize: true }) : "—"}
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
                  ? `Disable ${schedule.name}`
                  : `Enable ${schedule.name}`
              }
              onCheckedChange={() => onToggle()}
            />
            <IconButton
              label="Run now"
              disabled={pending || !schedule.enabled}
              onClick={onRunNow}
              icon={<Play className="size-3.5" />}
            />
            <IconButton
              label="Delete"
              disabled={pending}
              onClick={onDelete}
              icon={<Trash2 className="size-3.5" />}
            />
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
  const now = useWallDate();
  const visible = useSectionVisible();
  const rowKey = schedule.schedule_key;
  const target = nodeScheduleTarget(schedule);
  const logs = useQuery({
    // Under the list's key: a Host's report that a schedule changed reads these again too.
    queryKey: ["schedules", "logs", rowKey],
    queryFn: ({ signal }) => client.nodeSchedules.logs(target, 200, signal),
    enabled: visible,
    staleTime: 0,
  });
  const runs = useQuery({
    queryKey: ["schedules", "runs", rowKey],
    queryFn: ({ signal }) => client.nodeSchedules.runs(target, 50, signal),
    enabled: visible,
    staleTime: 0,
  });

  return (
    <div className="space-y-3 py-2 text-xs">
      {schedule.last_error && (
        <div>
          <div className="font-medium text-destructive">Last error</div>
          <ScrollArea className="mt-1 rounded bg-background" viewportClassName="max-h-40" showHorizontalScrollbar>
            <pre className="w-max min-w-full p-2 font-mono text-[11px] text-destructive">
              {schedule.last_error}
            </pre>
          </ScrollArea>
        </div>
      )}
      <div>
        <div className="font-medium text-muted-foreground">
          Run history{runs.data ? ` (${runs.data.length})` : ""}
        </div>
        <DetailResult query={runs} name="run history">
          {(rows) => rows.length ? (
            <ul className="mt-1 space-y-0.5 text-muted-foreground">
              {rows.map((r) => (
                <li key={r.id}>
                  {formatRelative(r.ran_at, now, { capitalize: true })} · {r.ok === null ? "…" : r.ok ? "✓" : "✗"}
                  {r.note ? ` · ${r.note}` : ""}
                </li>
              ))}
            </ul>
          ) : (
            <p className="mt-1 text-muted-foreground">No runs recorded yet</p>
          )}
        </DetailResult>
      </div>
      <div>
        <div className={cn("items-center gap-1 font-medium text-muted-foreground", FLEX)}>
          Logs {logs.data ? `(${logs.data.source})` : ""}
          {logs.data && (
            <IconButton
              label="Refresh logs"
              disabled={logs.isFetching}
              onClick={() => void logs.refetch()}
              icon={<RefreshCw className="size-3.5" />}
            />
          )}
        </div>
        <DetailResult query={logs} name="logs">
          {({ lines }) => lines.length ? (
            <ScrollArea className="mt-1 rounded bg-background" viewportClassName="max-h-48" showHorizontalScrollbar>
              <pre className="w-max min-w-full p-2 font-mono text-[11px] text-muted-foreground">
                {lines.join("\n")}
              </pre>
            </ScrollArea>
          ) : (
            <p className="mt-1 text-muted-foreground">No logs recorded yet</p>
          )}
        </DetailResult>
      </div>
    </div>
  );
}

function DetailResult<T>({ query, name, children }: {
  query: UseQueryResult<T>;
  name: string;
  children: (data: T) => React.ReactNode;
}) {
  // Keep a successful read visible through a failed refresh.
  if (query.data !== undefined) return children(query.data);
  if (query.error) {
    return (
      <InlineError className="mt-1" onRetry={() => void query.refetch()} retryDisabled={query.isFetching} retryLabel={RETRY}>
        {`Could not load ${name}.`}
      </InlineError>
    );
  }
  return <Spinner className="mt-1" label={`Loading ${name}`} />;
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
