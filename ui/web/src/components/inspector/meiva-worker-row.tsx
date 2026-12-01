import { useTranslations } from "next-intl";
import Link from "next/link";

import { RowActivity } from "@/components/agents/row-activity";
import { useSyncedShimmer } from "@/components/ui/use-synced-shimmer";
import { type MeivaWorker } from "@/lib/contracts/types";
import { formatRelative } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { harnessLabel } from "@/lib/harness/harness";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";

export function MeivaWorkerRow({ worker, now, onNavigate }: {
  worker: MeivaWorker;
  now: Date;
  onNavigate?: () => void;
}) {
  const t = useTranslations("agentRow");
  const working = worker.status === "running";
  const titleRef = useSyncedShimmer(working);
  const label = worker.label ? `#${worker.id} · ${worker.label}` : `#${worker.id}`;
  const hasActivity =
    worker.active_schedules_count > 0 ||
    worker.active_shells_count > 0 ||
    worker.active_workers_count > 0;
  return (
    <li>
      <Link
        href={`/?agent_id=${worker.id}`}
        prefetch={false}
        onNavigate={(event) => {
          event.preventDefault();
          useStore.getState().setActiveId(worker.id);
          onNavigate?.();
        }}
        className={cn(FLEX, MIN_W_0, "items-center gap-2 rounded-md border border-border bg-sidebar-accent/40 px-2.5 py-2 hover:bg-sidebar-accent focus-visible:outline-ring")}
        title={label}
      >
        <span className={cn(MIN_W_0, FLEX_1)}>
          <span
            ref={titleRef}
            className={cn("block truncate text-xs font-medium", working && "agent-title-working")}
          >
            {label}
          </span>
          {working ? <span className="sr-only">{t("statusWorking")}</span> : null}
          <span className="block truncate text-[10.5px] text-muted-foreground">
            {harnessLabel(worker.harness)}
          </span>
        </span>
        {hasActivity ? (
          <span className={cn(FLEX, "shrink-0 items-center")}>
            <RowActivity agent={worker} />
          </span>
        ) : null}
        <time
          dateTime={worker.last_active_at}
          title={worker.last_active_at}
          className="shrink-0 text-right text-[10.5px] text-muted-foreground"
        >
          {formatRelative(worker.last_active_at, now)}
        </time>
      </Link>
    </li>
  );
}
