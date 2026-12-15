"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CalendarClock } from "lucide-react";
import { useTranslations } from "next-intl";
import { useState, useSyncExternalStore } from "react";

import { InlineError } from "@/components/ui/inline-error";
import { Spinner } from "@/components/ui/spinner";
import {
  Table,
  TableBody,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { useBrowser } from "@/lib/browser/browser-provider";
import type { NodeSchedulesSnapshot, ScheduleSummary } from "@/lib/contracts/types";
import { errMsg } from "@/lib/contracts/errors";
import { cn } from "@/lib/format/utils";
import { FLEX, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";
import { useApi } from "@/lib/transport/transport-context";

import { useSectionVisible } from "../visibility";
import { nodeScheduleTarget, ScheduleRow, scheduleRowKey } from "./_schedule_components";

const SCHEDULES_QUERY_KEY = ["schedules"] as const;
type ScheduleFilter = "all" | "system" | "agent";

function scheduleFilter(value: string): ScheduleFilter | null {
  if (value === "all" || value === "system" || value === "agent") {
    return value;
  }
  return null;
}

function readScheduleQueryId(search: string): number | null {
  const raw = new URLSearchParams(search).get("schedule");
  if (raw === null || !/^\d+$/.test(raw)) return null;
  const parsed = Number.parseInt(raw, 10);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
}

const subscribeNoop = () => () => undefined;

export function SchedulesPanel({
  focusedScheduleId = null,
}: {
  focusedScheduleId?: number | null;
}) {
  const client = useApi();
  const t = useTranslations("schedules");
  const queryClient = useQueryClient();
  const showToast = useStore((s) => s.showToast);
  const visible = useSectionVisible();

  const { data: snapshot, isLoading, error } = useQuery({
    queryKey: SCHEDULES_QUERY_KEY,
    queryFn: async ({ signal }): Promise<NodeSchedulesSnapshot> => {
      if (client.nodeSchedules) return client.nodeSchedules.list(signal);
      const list = await client.listSchedules();
      return { observed_at: "", schedules: list, unavailable_nodes: [] };
    },
    refetchInterval: 15_000,
    enabled: visible,
  });

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: SCHEDULES_QUERY_KEY });
  };
  const onErr = (verb: string) => (err: unknown) => showToast(`${verb} failed: ${errMsg(err)}`);

  const deleteMutation = useMutation({
    mutationFn: (schedule: ScheduleSummary) => {
      const target = nodeScheduleTarget(schedule);
      if (client.nodeSchedules && target !== null) return client.nodeSchedules.delete(target);
      return client.deleteSchedule(schedule.id);
    },
    onSuccess: invalidate,
    onError: onErr("Delete"),
  });
  const startMutation = useMutation({
    mutationFn: (schedule: ScheduleSummary): Promise<ScheduleSummary> => {
      const target = nodeScheduleTarget(schedule);
      if (client.nodeSchedules && target !== null) return client.nodeSchedules.start(target);
      return client.startSchedule(schedule.id);
    },
    onSuccess: invalidate,
    onError: onErr("Start"),
  });
  const stopMutation = useMutation({
    mutationFn: (schedule: ScheduleSummary): Promise<ScheduleSummary> => {
      const target = nodeScheduleTarget(schedule);
      if (client.nodeSchedules && target !== null) return client.nodeSchedules.stop(target);
      return client.stopSchedule(schedule.id);
    },
    onSuccess: invalidate,
    onError: onErr("Stop"),
  });
  const runNowMutation = useMutation({
    mutationFn: (schedule: ScheduleSummary): Promise<ScheduleSummary> => {
      const target = nodeScheduleTarget(schedule);
      if (client.nodeSchedules && target !== null) return client.nodeSchedules.runNow(target);
      return client.restartSchedule(schedule.id);
    },
    onSuccess: () => {
      invalidate();
      showToast(t("triggered"));
    },
    onError: onErr("Run now"),
  });

  const { navigation } = useBrowser();
  const urlDeepLinkId = useSyncExternalStore(
    subscribeNoop,
    () => {
      const where = navigation.location();
      return where === null ? null : readScheduleQueryId(where.search);
    },
    () => null,
  );
  const deepLinkId = focusedScheduleId ?? urlDeepLinkId;
  const [userExpanded, setUserExpanded] = useState<{
    forTarget: number | null;
    key: string | null;
  } | null>(null);
  const isRowExpanded = (schedule: ScheduleSummary) => {
    const key = scheduleRowKey(schedule);
    if (userExpanded !== null && userExpanded.forTarget === deepLinkId) {
      return userExpanded.key === key;
    }
    return deepLinkId !== null && schedule.id === deepLinkId;
  };
  const highlightedId = deepLinkId;
  const [filter, setFilter] = useState<ScheduleFilter>("all");

  if (isLoading) {
    return (
      <div className={cn("justify-center py-12", FLEX)}>
        <Spinner className="size-6" />
      </div>
    );
  }
  if (error && !snapshot) {
    return (
      <div className={cn("p-8 justify-center", FLEX)}>
        <InlineError>{t("couldntLoad")}</InlineError>
      </div>
    );
  }

  const schedules = snapshot?.schedules;
  const unavailableNodes = snapshot?.unavailable_nodes ?? [];
  const registered = (schedules ?? []).filter(
    (schedule) => schedule.status !== "completed" && schedule.status !== "cancelled",
  );
  const shown = registered.filter((schedule) => {
    if (filter === "system") return schedule.owner_agent_id == null;
    if (filter === "agent") return schedule.owner_agent_id != null;
    return true;
  });

  return (
    <div className="space-y-4">
      <div className={cn("items-center justify-between", FLEX)}>
        <div className={cn("items-center gap-2", FLEX)}>
          <CalendarClock className="size-4" />
          <h3 className="text-sm font-semibold">{t("pageTitle")}</h3>
          <span className="text-xs text-muted-foreground">({shown.length}/{registered.length})</span>
          <select
            aria-label="Schedule scope"
            className="h-8 rounded-md border border-border bg-background px-2 text-xs"
            value={filter}
            onChange={(event) => {
              const nextFilter = scheduleFilter(event.target.value);
              if (nextFilter !== null) setFilter(nextFilter);
            }}
          >
            <option value="all">{t("scopeAll")}</option>
            <option value="system">{t("scopeSystem")}</option>
            <option value="agent">{t("scopeAgent")}</option>
          </select>
        </div>
      </div>

      {unavailableNodes.length > 0 && (
        <p
          role="status"
          className="rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-xs text-destructive"
        >
          {t("unavailableHosts", { hosts: unavailableNodes.join(", ") })}
        </p>
      )}

      {shown.length === 0 ? (
        <p className="text-xs text-muted-foreground py-4 text-center">{t("noSchedules")}</p>
      ) : (
        <div className={cn("border border-border rounded-md", OVERFLOW_HIDDEN)}>
          <Table className="[&_th]:border-r [&_th]:border-border [&_th:last-child]:border-r-0 [&_td]:border-r [&_td]:border-border [&_td:last-child]:border-r-0">
            <TableHeader>
              <TableRow>
                <TableHead className="w-6" />
                <TableHead className="w-16">{t("id")}</TableHead>
                <TableHead className="w-28">{t("status")}</TableHead>
                <TableHead>{t("name")}</TableHead>
                <TableHead>{t("trigger")}</TableHead>
                <TableHead>{t("nextRun")}</TableHead>
                <TableHead>{t("description")}</TableHead>
                <TableHead className="w-28" />
              </TableRow>
            </TableHeader>
            <TableBody>
              {shown.map((s) => {
                const rowKey = scheduleRowKey(s);
                const expanded = isRowExpanded(s);
                return (
                  <ScheduleRow
                    key={rowKey}
                    schedule={s}
                    highlighted={highlightedId === s.id}
                    pending={[startMutation, stopMutation, runNowMutation, deleteMutation].some(
                      (mutation) =>
                        mutation.isPending &&
                        scheduleRowKey(mutation.variables) === rowKey,
                    )}
                    expanded={expanded}
                    onExpand={() =>
                      setUserExpanded({
                        forTarget: deepLinkId,
                        key: expanded ? null : rowKey,
                      })
                    }
                    onToggle={() =>
                      (s.enabled ? stopMutation : startMutation).mutate(s)
                    }
                    onRunNow={() => runNowMutation.mutate(s)}
                    onDelete={() => {
                      if (window.confirm(t("deleteConfirm", { name: s.name }))) {
                        deleteMutation.mutate(s);
                      }
                    }}
                  />
                );
              })}
            </TableBody>
          </Table>
        </div>
      )}
    </div>
  );
}
