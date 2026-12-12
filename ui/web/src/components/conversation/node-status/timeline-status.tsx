"use client";

import { useTranslations } from "next-intl";

import type { AgentExecution } from "@/lib/timeline/node-timeline-status";

const EXECUTION = {
  running: true,
  idle: true,
  last_running: true,
  last_idle: true,
  unknown: true,
} satisfies Record<AgentExecution, true>;

export function AgentExecutionStatus({ execution }: { execution: AgentExecution }) {
  const t = useTranslations("timeline.execution");
  const known = Object.hasOwn(EXECUTION, execution);
  if (!known) console.warn("[timeline] Unknown execution status", execution);

  return <span role="status" className="text-xs font-medium text-foreground">{t(known ? execution : "unknown")}</span>;
}
