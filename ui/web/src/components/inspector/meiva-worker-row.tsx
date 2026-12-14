import { useTranslations } from "next-intl";
import Link from "next/link";

import { RowActivity } from "@/components/agents/row-activity";
import { useSyncedShimmer } from "@/components/ui/use-synced-shimmer";
import { liveConversationLabel, type ConversationAddress, type LiveSubagent, type MeivaWorker } from "@/lib/contracts/types";
import { formatRelative } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { harnessLabel } from "@/lib/harness/harness";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";

export function MeivaWorkerRow({ worker, now, onNavigate, liveAddress }: {
  worker: MeivaWorker | LiveSubagent;
  liveAddress?: ConversationAddress;
  now: Date;
  onNavigate?: () => void;
}) {
  const t = useTranslations("agentRow");
  const tInspector = useTranslations("inspector");
  const working = worker.status === "running";
  const titleRef = useSyncedShimmer(working);
  const live = "agent" in worker;
  const isHarness = !live && (worker.source === "harness" || worker.id == null);
  const harnessName = harnessLabel(worker.harness);
  const harnessScope = tInspector("harnessSessionScope", { harness: harnessName });
  const label = live ? liveConversationLabel(worker) : isHarness
    ? (worker.label ?? tInspector("unnamed"))
    : (worker.label ? `#${worker.id} · ${worker.label}` : `#${worker.id}`);
  const subtitle = live
    ? [harnessName, worker.model, worker.node].filter(Boolean).join(" · ")
    : isHarness ? harnessScope : harnessName;
  const timestamp = worker.last_active_at ?? (live ? null : worker.started_at) ?? null;
  const rowClass = cn(
    FLEX,
    MIN_W_0,
    "items-center gap-2 rounded-md border border-border bg-sidebar-accent/40 px-2.5 py-2",
  );
  const content = (
    <>
      <span className={cn(MIN_W_0, FLEX_1)}>
        <span
          ref={titleRef}
          className={cn("block truncate text-xs font-medium", working && "agent-title-working")}
        >
          {label}
        </span>
        {working ? <span className="sr-only">{t("statusWorking")}</span> : live ? <span className="sr-only">{t("statusIdling")}</span> : null}
        <span className="block truncate text-[10.5px] text-muted-foreground">
          {subtitle}
        </span>
      </span>
      {!live && (worker.active_schedules_count > 0 || worker.active_shells_count > 0 || worker.active_workers_count > 0) ? (
        <span className={cn(FLEX, "shrink-0 items-center")}>
          <RowActivity agent={worker} />
        </span>
      ) : null}
      {timestamp != null ? (
        <time
          dateTime={timestamp}
          title={timestamp}
          className="shrink-0 text-right text-[10.5px] text-muted-foreground"
        >
          {formatRelative(timestamp, now)}
        </time>
      ) : null}
    </>
  );

  const address = live ? liveAddress : isHarness ? undefined : worker.id;
  if (address == null) {
    return (
      <li>
        <div className={rowClass} title={isHarness ? `${label} · ${harnessScope}` : label}>
          {content}
        </div>
      </li>
    );
  }

  return (
    <li>
      <Link
        href={`/?agent_id=${address}`}
        prefetch={false}
        onNavigate={(event) => {
          event.preventDefault();
          useStore.getState().setActiveId(address);
          onNavigate?.();
        }}
        className={cn(rowClass, "hover:bg-sidebar-accent focus-visible:outline-ring")}
        title={label}
      >
        {content}
      </Link>
    </li>
  );
}
