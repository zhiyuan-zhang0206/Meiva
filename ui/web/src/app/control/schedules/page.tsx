"use client";

// meiva:note
// /control/schedules — registered schedule inventory: status, scope, trigger
// timing, natural-language drafting, enable/disable switch, run-now, logs,
// and run history.
//
// Backed by /api/schedules (gateway/schedules/router.py). Historical completed
// and cancelled rows are hidden so the table stays focused on active and
// manually disabled schedules.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CalendarClock, Sparkles } from "lucide-react";
import type { Route } from "next";
import { useTranslations } from "next-intl";
import { useRouter } from "next/navigation";
import { useCallback, useState, useSyncExternalStore } from "react";

import { Button } from "@/components/ui/button";
import { InlineError } from "@/components/ui/inline-error";
import { Input } from "@/components/ui/input";
import { Spinner } from "@/components/ui/spinner";
import {
  Table,
  TableBody,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { useBrowser } from "@/lib/browser/browser-provider";
import { errMsg } from "@/lib/contracts/errors";
import { cn } from "@/lib/format/utils";
import { isImeComposition } from "@/lib/input/enter-to-send";
import { FLEX, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";
import { useApi } from "@/lib/transport/transport-context";

import { useSectionVisible } from "../visibility";
import { ScheduleRow } from "./_schedule_components";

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

// meiva:note
// This route is the schedules page's composition root: it reads the router and hands the shell a
// `navigate`, so a test passes a spy instead of replacing `next/navigation`.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
export default function SchedulesPage() {
  return <SchedulesPanel />;
}

export function SchedulesPanel({
  focusedScheduleId = null,
  onDone,
}: {
  focusedScheduleId?: number | null;
  onDone?: () => void;
}) {
  const router = useRouter();
  const navigate = useCallback((href: Route) => {
    if (onDone && href === "/") {
      onDone();
      return;
    }
    router.push(href);
  }, [onDone, router]);
  return <SchedulesPageView navigate={navigate} focusedScheduleId={focusedScheduleId} />;
}

export interface SchedulesPageViewProps {
  navigate: (href: Route) => void;
  focusedScheduleId?: number | null;
}

export function SchedulesPageView({ navigate, focusedScheduleId = null }: SchedulesPageViewProps) {
  const client = useApi();
  const t = useTranslations("schedules");
  const queryClient = useQueryClient();
  const showToast = useStore((s) => s.showToast);
  const setActiveId = useStore((s) => s.setActiveId);
  const visible = useSectionVisible();

  const { data: schedules, isLoading, error } = useQuery({
    queryKey: SCHEDULES_QUERY_KEY,
    queryFn: client.listSchedules,
    refetchInterval: 15_000,
    enabled: visible,
  });

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: SCHEDULES_QUERY_KEY });
  };
  const onErr = (verb: string) => (err: unknown) => showToast(`${verb} failed: ${errMsg(err)}`);

  const deleteMutation = useMutation({
    mutationFn: (id: number) => client.deleteSchedule(id),
    onSuccess: invalidate,
    onError: onErr("Delete"),
  });
  const startMutation = useMutation({
    mutationFn: (id: number) => client.startSchedule(id),
    onSuccess: invalidate,
    onError: onErr("Start"),
  });
  const stopMutation = useMutation({
    mutationFn: (id: number) => client.stopSchedule(id),
    onSuccess: invalidate,
    onError: onErr("Stop"),
  });
  const runNowMutation = useMutation({
    mutationFn: (id: number) => client.restartSchedule(id),
    onSuccess: () => {
      invalidate();
      showToast(t("triggered"));
    },
    onError: onErr("Run now"),
  });

  // meiva:note
  // --- natural-language create: spawn a writer agent, open its conversation ---
  const [nl, setNl] = useState("");
  const draftMutation = useMutation({
    mutationFn: (text: string) => client.draftSchedule(text),
    retry: false,
    onSuccess: (res) => {
      setNl("");
      setActiveId(res.agent_id);
      showToast(t("writerCreated", { id: res.agent_id }));
      navigate("/");
    },
    onError: onErr("Draft"),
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
    id: number | null;
  } | null>(null);
  const expandedId =
    userExpanded !== null && userExpanded.forTarget === deepLinkId
      ? userExpanded.id
      : deepLinkId;
  const highlightedId = deepLinkId;
  const [filter, setFilter] = useState<ScheduleFilter>("all");

  if (isLoading) {
    return (
      <div className={cn("justify-center py-12", FLEX)}>
        <Spinner className="size-6" />
      </div>
    );
  }
  // meiva:note
  // stale-while-error (Task #1051): a failed 15s poll must not swap the
  // table the user is looking at for an error page — only a cold failure
  // (nothing loaded yet) shows the error state.
  if (error && !schedules) {
    return (
      <div className={cn("p-8 justify-center", FLEX)}>
        <InlineError>{t("couldntLoad")}</InlineError>
      </div>
    );
  }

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

      <div className={cn("items-center gap-2", FLEX)}>
        <Input
          className="h-8 text-xs"
          placeholder={t("describeTask")}
          value={nl}
          onChange={(e) => setNl(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !isImeComposition(e) && nl.trim() && !draftMutation.isPending) {
              draftMutation.mutate(nl.trim());
            }
          }}
        />
        <Button
          type="button"
          size="sm"
          disabled={!nl.trim() || draftMutation.isPending}
          onClick={() => draftMutation.mutate(nl.trim())}
        >
          {draftMutation.isPending ? (
            <Spinner className="mr-1 size-3.5" />
          ) : (
            <Sparkles className="size-3.5 mr-1" />
          )}
          {t("createSchedule")}
        </Button>
      </div>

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
              {shown.map((s) => (
                <ScheduleRow
                  key={s.id}
                  schedule={s}
                  highlighted={highlightedId === s.id}
                  pending={[startMutation, stopMutation, runNowMutation, deleteMutation].some(
                    (mutation) => mutation.isPending && mutation.variables === s.id,
                  )}
                  expanded={expandedId === s.id}
                  onExpand={() =>
                    setUserExpanded((prev) => {
                      const current =
                        prev !== null && prev.forTarget === deepLinkId ? prev.id : deepLinkId;
                      return {
                        forTarget: deepLinkId,
                        id: current === s.id ? null : s.id,
                      };
                    })
                  }
                  onToggle={() =>
                    (s.enabled ? stopMutation : startMutation).mutate(s.id)
                  }
                  onRunNow={() => runNowMutation.mutate(s.id)}
                  onDelete={() => {
                    if (window.confirm(t("deleteConfirm", { name: s.name }))) {
                      deleteMutation.mutate(s.id);
                    }
                  }}
                />
              ))}
            </TableBody>
          </Table>
        </div>
      )}
    </div>
  );
}
