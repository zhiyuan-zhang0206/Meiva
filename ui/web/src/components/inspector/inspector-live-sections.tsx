"use client";

import { modelLabel } from "@/lib/contracts/models";

import {
  HeartPulse,
  SlidersHorizontal,
} from "lucide-react";
import { useTranslations } from "next-intl";

import { Metric, Section } from "@/components/inspector/inspector-section";
import { AGENT_ACTIVITIES } from "@/components/agents/row-activity";
import { useSyncedShimmer } from "@/components/ui/use-synced-shimmer";
import type { Harness } from "@/lib/harness/harness";
import {
  type AgentInspectLive,
  type InspectorScheduleInfo,
} from "@/lib/contracts/types";
import { formatRelative } from "@/lib/format/time";
import { useNow } from "@/lib/format/now/use-now";
import { useTimeFormat } from "@/lib/format/use-time-format";
import { cn } from "@/lib/format/utils";
import { harnessLabel } from "@/lib/harness/harness";
import { useStore } from "@/lib/state/store";
import { useWallNow } from "@/lib/transport/transport-context";

import { formatInterval, InspectReadError } from "./inspector-cost-section";

function formatCronFrequency(expr: string | null | undefined): string {
  if (!expr) return "cron";
  const parts = expr.trim().split(/\s+/);
  if (parts.length !== 5) return expr.trim();
  const [minute, hour, dom, month, dow] = parts;
  if (minute === "*" && hour === "*" && dom === "*" && month === "*" && dow === "*") {
    return "every 1m";
  }
  const everyMin = /^\*\/(\d+)$/.exec(minute);
  if (everyMin && hour === "*" && dom === "*" && month === "*" && dow === "*") {
    return `every ${everyMin[1]}m`;
  }
  const isFixedNum = (value: string) => /^\d+$/.test(value);
  if (isFixedNum(minute) && hour === "*" && dom === "*" && month === "*" && dow === "*") {
    return "hourly";
  }
  const everyHour = /^\*\/(\d+)$/.exec(hour);
  if (isFixedNum(minute) && everyHour && dom === "*" && month === "*" && dow === "*") {
    return `every ${everyHour[1]}h`;
  }
  if (isFixedNum(minute) && isFixedNum(hour) && dom === "*" && month === "*") {
    return dow === "*" ? "daily" : "weekly";
  }
  if (isFixedNum(minute) && isFixedNum(hour) && dom !== "*" && month === "*" && dow === "*") {
    return "monthly";
  }
  return expr.trim();
}

type ScheduleRow = Omit<InspectorScheduleInfo, "placement_status"> & {
  placement_status?: InspectorScheduleInfo["placement_status"];
};

function formatScheduleFrequency(schedule: ScheduleRow): string {
  if (schedule.trigger_kind === "at") return "once";
  if (schedule.trigger_kind === "every" && schedule.interval_seconds != null) {
    return `every ${formatInterval(schedule.interval_seconds)}`;
  }
  if (schedule.trigger_kind === "cron") {
    return formatCronFrequency(schedule.cron_expr);
  }
  return schedule.trigger_kind;
}

function scheduleTriggerLabel(schedule: ScheduleRow): string {
  if (schedule.trigger_kind === "cron" && schedule.cron_expr) {
    return `cron ${schedule.cron_expr}`;
  }
  if (schedule.trigger_kind === "every" && schedule.interval_seconds != null) {
    return `every ${formatInterval(schedule.interval_seconds)}`;
  }
  if (schedule.trigger_kind === "at" && schedule.run_at) {
    return `at ${schedule.run_at}`;
  }
  return schedule.trigger_kind;
}

export function SchedulesSection({ schedules, currentOwner = false }: {
  schedules: readonly ScheduleRow[] | undefined;
  currentOwner?: boolean;
}) {
  const now = useNow(1_000, useWallNow());
  const t = useTranslations("inspector");
  const { formatAbsolute } = useTimeFormat();
  if (!schedules?.length) return null;
  const { Icon, section, title } = AGENT_ACTIVITIES.schedules;

  return (
    <Section
      icon={<Icon className="size-3" aria-hidden />}
      title={t(title)}
      focusTarget={section}
      badge={String(schedules.length)}
    >
      <ul className="space-y-1">
        {schedules.map((s, index) => (
          <ScheduleItemRow
            key={s.source === "harness" ? `harness:${s.external_id ?? index}` : `platform:${s.id ?? index}`}
            schedule={s}
            now={now}
            currentOwner={currentOwner}
            formatAbsolute={formatAbsolute}
          />
        ))}
      </ul>
    </Section>
  );
}

function ScheduleItemRow({
  schedule,
  now,
  currentOwner,
  formatAbsolute,
}: {
  schedule: ScheduleRow;
  now: Date;
  currentOwner: boolean;
  formatAbsolute: (instant: string) => string;
}) {
  const t = useTranslations("inspector");
  const openSettingsModal = useStore((s) => s.openSettingsModal);
  const isHarness = schedule.source === "harness";
  const scheduleId =
    !currentOwner && !isHarness && schedule.id != null && Number.isFinite(schedule.id) && schedule.id > 0
      ? schedule.id
      : null;
  const isCluster = !currentOwner && !isHarness && schedule.owner_agent_id == null;
  const running = schedule.status === "running";
  const titleRef = useSyncedShimmer(running);
  const harnessName = schedule.harness ? harnessLabel(schedule.harness) : t("sourceHarness");
  const hostOffline = schedule.enabled && schedule.placement_status != null && schedule.placement_status !== "ok";
  const next = schedule.enabled && !hostOffline ? schedule.next_launch_at : null;
  const rightLabel = !schedule.enabled
    ? t("scheduleStatusPaused")
    : hostOffline
      ? t("scheduleStatusHostOffline")
      : formatScheduleFrequency(schedule);
  const tooltipParts = [
    schedule.name,
    scheduleTriggerLabel(schedule),
    schedule.machine,
  ];
  if (hostOffline && schedule.placement_reason) tooltipParts.push(schedule.placement_reason);
  if (isHarness) tooltipParts.push(t("harnessSessionScope", { harness: harnessName }));
  else if (isCluster) tooltipParts.push(t("scheduleScopeCluster"));
  const tooltip = tooltipParts.join(" · ");

  const rowClass =
    "flex items-center gap-2 rounded border border-black/[0.06] dark:border-white/[0.08] bg-sidebar-accent/40 dark:bg-[#33322C] px-2.5 py-1.5 font-mono text-[11px] leading-[16px]";
  const content = (
    <>
      <span
        ref={titleRef}
        className={cn(
          "truncate text-foreground dark:text-[#f0ede7]",
          running && "agent-title-working",
        )}
      >
        {schedule.name}
      </span>
      {isHarness ? (
        <span
          data-testid="schedule-source-harness"
          className="shrink-0 rounded bg-muted px-1 py-0.5 text-[9.5px] leading-none text-muted-foreground"
        >
          {harnessName}
        </span>
      ) : isCluster ? (
        <span
          data-testid="schedule-scope-cluster"
          className="shrink-0 rounded bg-muted px-1 py-0.5 text-[9.5px] leading-none text-muted-foreground"
        >
          {t("scheduleScopeCluster")}
        </span>
      ) : null}
      <span
        className={cn(
          "ml-auto shrink-0 tabular-nums",
          hostOffline ? "text-destructive" : "text-muted-foreground",
        )}
      >
        {rightLabel}
        {next && <> · <time dateTime={next} title={formatAbsolute(next)}>{formatRelative(next, now)}</time></>}
      </span>
    </>
  );

  if (scheduleId === null) {
    return (
      <li>
        <span className={rowClass} title={tooltip}>
          {content}
        </span>
      </li>
    );
  }

  return (
    <li>
      <button
        type="button"
        onClick={() => openSettingsModal({ anchor: "schedules", scheduleId })}
        title={tooltip}
        className={`${rowClass} w-full cursor-pointer text-left hover:bg-sidebar-accent`}
      >
        {content}
      </button>
    </li>
  );
}

const SKILL_LIST_KEYS = new Set([
  "skills_to_inject_into_system_prompt",
  "skills_to_expand_at_start",
]);

function displaySkillName(name: string): string {
  return name === "*" ? name : name.replace(/_/g, "-");
}

export function ConfigurationSection({ harness, inspect }: {
  harness?: Harness;
  inspect: Pick<AgentInspectLive, "config_overlay">;
}) {
  const { llm_model: model, ...overlay } = inspect.config_overlay;
  const entries = Object.entries(overlay);
  const t = useTranslations("inspector");
  return (
    <Section icon={<SlidersHorizontal className="size-3" />} title={t("sectionConfigOverlay")}>
      <div className="grid grid-cols-2 gap-1">
        <Metric label={t("metricHarness")} value={harness ? harnessLabel(harness) : "—"} />
        <Metric label={t("metricModel")} value={typeof model === "string" ? modelLabel(model) : "—"} />
      </div>
      {entries.length > 0 && (
        <dl className="space-y-1">
          {entries.map(([k, v]) => (
            <div
              key={k}
              className="rounded border border-black/[0.06] dark:border-white/[0.08] bg-sidebar-accent/40 dark:bg-[#33322C] px-2.5 py-1.5 font-mono text-[11px] leading-[16px]"
            >
              <dt className="break-all text-[10.5px] text-muted-foreground">{k}</dt>
              <dd className="mt-0.5 break-all text-foreground dark:text-[#f0ede7]">{formatValue(SKILL_LIST_KEYS.has(k) && Array.isArray(v) ? v.map(displaySkillName) : v)}</dd>
            </div>
          ))}
        </dl>
      )}
    </Section>
  );
}

interface LiveLiveness {
  inspect: AgentInspectLive | undefined;
  pending: boolean;
  errorMessage: string;
  fetching: boolean;
  onRetry: () => void;
}

interface FrozenLiveness {
  frozen: true;
  created: string | null | undefined;
  machine: string | undefined;
  pending: boolean;
  failure?: { fetching: boolean; retry: () => void };
}

export function LivenessSection(props: LiveLiveness | FrozenLiveness) {
  const t = useTranslations("inspector");
  const tStatus = useTranslations("agentRow");
  const frozen = "frozen" in props;
  const inspect = frozen ? undefined : props.inspect;
  const offline = inspect?.liveness_state === "offline";
  const status = inspect === undefined ? undefined
    : tStatus(offline ? "statusOffline" : inspect.status === "running" ? "statusWorking" : "statusIdling");
  return (
    <Section
      icon={<HeartPulse className={cn("size-3", offline && "text-destructive")} />}
      title={t("sectionLiveness")}
      loading={!inspect && props.pending}
    >
      {frozen || inspect ? (
        <LivenessMetrics
          created={frozen ? props.created : inspect?.spawned_at}
          machine={frozen ? props.machine : inspect?.machine}
          status={status}
          unavailable={frozen && props.failure !== undefined}
        />
      ) : !props.pending ? (
        <InspectReadError
          message={props.errorMessage}
          retryLabel={t("retryInspector")}
          pending={props.fetching}
          onRetry={props.onRetry}
        />
      ) : null}
      {frozen && props.failure && (
        <InspectReadError
          message={t("loadFailed")}
          retryLabel={t("retryInspector")}
          pending={props.failure.fetching}
          onRetry={props.failure.retry}
        />
      )}
    </Section>
  );
}

export function CurrentLivenessSection({ machine, created }: { machine: string; created?: string }) {
  const t = useTranslations("inspector");
  return (
    <Section icon={<HeartPulse className="size-3" />} title={t("sectionLiveness")}>
      <LivenessMetrics machine={machine} created={created} status={undefined} unavailable={false} />
    </Section>
  );
}

function LivenessMetrics({ created, machine, status, unavailable }: {
  created: string | null | undefined;
  machine: string | undefined;
  status: string | undefined;
  unavailable: boolean;
}) {
  const t = useTranslations("inspector");
  const now = useNow(1_000, useWallNow());
  const { formatAbsolute } = useTimeFormat();
  const creation = created
    ? `${formatRelative(created, now, { capitalize: true })}, ${formatAbsolute(created)}`
    : t("noData");
  return (
    <div className="grid grid-cols-2 gap-1">
      {(created != null || !unavailable) && <Metric className="col-span-2" label={t("metricCreated")} value={creation} />}
      {(machine !== undefined || !unavailable) && <Metric label={t("metricMachine")} value={machine ?? t("noData")} />}
      {status !== undefined && <Metric label={t("metricStatus")} value={status} />}
    </div>
  );
}

function formatValue(v: unknown): string {
  return typeof v === "string" ? v : JSON.stringify(v);
}
