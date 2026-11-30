import { useTranslations } from "next-intl";
import Link from "next/link";

import type { MeivaWorker } from "@/lib/contracts/types";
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
  const status = t(worker.status === "running" ? "statusWorking"
    : worker.status === "idling" ? "statusIdling" : "statusTerminated");
  const label = worker.label ? `#${worker.id} · ${worker.label}` : `#${worker.id}`;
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
        <span
          role="img"
          aria-label={status}
          title={status}
          className={cn("size-1.5 shrink-0 rounded-full",
            worker.status === "running" ? "bg-sky-500" : "bg-muted-foreground/50")}
        />
        <span className={cn(MIN_W_0, FLEX_1)}>
          <span className="block truncate text-xs font-medium">{label}</span>
          <span className="block text-[10.5px] text-muted-foreground">{harnessLabel(worker.harness)}</span>
        </span>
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
