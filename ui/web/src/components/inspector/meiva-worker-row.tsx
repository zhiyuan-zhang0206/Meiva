import { useTranslations } from "next-intl";
import Link from "next/link";

import { RowActivity } from "@/components/agents/row-activity";
import { WorkingRing } from "@/components/ui/working-ring";
import {
  isAgentUuid,
  liveConversationAddress,
  liveConversationLabel,
  type ConversationAddress,
  type LiveSubagent,
  type MeivaWorker,
} from "@/lib/contracts/types";
import { formatRelative } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { harnessLabel } from "@/lib/harness/harness";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";

export function MeivaWorkerRow({ worker, now, onNavigate }: {
  worker: MeivaWorker | LiveSubagent;
  now: Date;
  onNavigate?: () => void;
}) {
  const t = useTranslations("agentRow");
  const tInspector = useTranslations("inspector");
  const working = worker.status === "running";
  const legacyId = "id" in worker ? worker.id : undefined;
  const isHarness = worker.source === "harness" || (!("agent" in worker) && legacyId == null);
  const live = !isHarness && "agent" in worker && worker.agent != null;
  const harnessName = harnessLabel(worker.harness);
  const harnessScope = tInspector("harnessSessionScope", { harness: harnessName });
  const label = live && worker.agent != null
    ? liveConversationLabel({ agent: worker.agent, alias: worker.alias, label: worker.label })
    : isHarness || legacyId == null
      ? (worker.label ?? tInspector("unnamed"))
      : (worker.label ? `#${legacyId} · ${worker.label}` : `#${legacyId}`);
  const subtitle = live
    ? [harnessName, worker.model, worker.node].filter(Boolean).join(" · ")
    : isHarness ? harnessScope : harnessName;
  const timestamp = worker.last_active_at ?? worker.started_at ?? null;
  const rowClass = cn(
    FLEX,
    MIN_W_0,
    "items-center gap-2 rounded-md border border-border bg-sidebar-accent/40 px-2.5 py-2",
  );
  const content = (
    <>
      <span className={cn(MIN_W_0, FLEX_1)}>
        <span className={cn("items-center gap-1.5", FLEX, MIN_W_0)}>
          <span className="truncate text-xs font-medium">{label}</span>
          {working ? <WorkingRing className="size-3 text-muted-foreground" /> : null}
        </span>
        {working ? <span className="sr-only">{t("statusWorking")}</span> : live ? <span className="sr-only">{t("statusIdling")}</span> : null}
        <span className="block truncate text-[10.5px] text-muted-foreground">
          {subtitle}
        </span>
      </span>
      {(worker.active_schedules_count > 0 || worker.active_shells_count > 0 || worker.active_workers_count > 0) ? (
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

  let address: ConversationAddress | undefined;
  if (!isHarness) {
    if (live && worker.agent != null) {
      if (isAgentUuid(worker.agent)) {
        address = liveConversationAddress({ agent: worker.agent, alias: worker.alias ?? null });
      } else if (worker.alias != null) {
        const numeric = Number(worker.alias);
        if (Number.isSafeInteger(numeric) && numeric > 0 && String(numeric) === worker.alias) {
          address = numeric;
        }
      }
    } else if (legacyId != null) {
      address = legacyId;
    }
  }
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
