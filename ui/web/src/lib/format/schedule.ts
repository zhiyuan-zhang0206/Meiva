export interface ScheduleTriggerLike {
  readonly trigger_kind: "at" | "cron" | "every" | null;
  readonly cron_expr?: string | null;
  readonly interval_seconds?: number | null;
  readonly run_at?: string | null;
}

export function formatInterval(seconds: number): string {
  if (seconds < 60) return `${seconds}s`;
  const m = Math.round(seconds / 60);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  if (h < 24) return m % 60 ? `${h}h ${m % 60}m` : `${h}h`;
  const d = Math.floor(h / 24);
  const remH = h % 24;
  return remH ? `${d}d ${remH}h` : `${d}d`;
}

export function formatCronFrequency(expr: string | null | undefined): string {
  if (!expr) return "cron";
  const parts = expr.trim().split(/\s+/);
  if (parts.length !== 5) return expr.trim();
  const [minute, hour, dom, month, dow] = parts;
  if (minute === "*" && hour === "*" && dom === "*" && month === "*" && dow === "*") {
    return "every 1m";
  }
  // A step resets at the next hour or day. Only even divisions have a fixed cadence.
  const everyMin = /^\*\/(\d+)$/.exec(minute);
  if (everyMin && 60 % Number(everyMin[1]) === 0 && hour === "*" && dom === "*" && month === "*" && dow === "*") {
    return `every ${everyMin[1]}m`;
  }
  const isFixedNum = (value: string) => /^\d+$/.test(value);
  if (isFixedNum(minute) && hour === "*" && dom === "*" && month === "*" && dow === "*") {
    return "hourly";
  }
  const everyHour = /^\*\/(\d+)$/.exec(hour);
  if (isFixedNum(minute) && everyHour && 24 % Number(everyHour[1]) === 0 && dom === "*" && month === "*" && dow === "*") {
    return `every ${everyHour[1]}h`;
  }
  if (isFixedNum(minute) && isFixedNum(hour) && dom === "*" && month === "*") {
    if (dow === "*") return "daily";
    if (isFixedNum(dow)) return "weekly";
  }
  if (isFixedNum(minute) && isFixedNum(hour) && isFixedNum(dom) && month === "*" && dow === "*") {
    return "monthly";
  }
  return expr.trim();
}

export function formatScheduleFrequency(schedule: ScheduleTriggerLike): string {
  if (schedule.trigger_kind === null) return "observed";
  if (schedule.trigger_kind === "at") return "once";
  if (schedule.trigger_kind === "every" && schedule.interval_seconds != null) {
    return `every ${formatInterval(schedule.interval_seconds)}`;
  }
  if (schedule.trigger_kind === "cron") {
    return formatCronFrequency(schedule.cron_expr);
  }
  return "unknown";
}

export function scheduleTriggerLabel(schedule: ScheduleTriggerLike): string {
  if (schedule.trigger_kind === null) return "Trigger unknown";
  if (schedule.trigger_kind === "cron" && schedule.cron_expr) {
    return `cron ${schedule.cron_expr}`;
  }
  if (schedule.trigger_kind === "every" && schedule.interval_seconds != null) {
    return `every ${formatInterval(schedule.interval_seconds)}`;
  }
  if (schedule.trigger_kind === "at" && schedule.run_at) {
    return `at ${schedule.run_at}`;
  }
  return formatScheduleFrequency(schedule);
}
