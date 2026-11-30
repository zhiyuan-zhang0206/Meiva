import { RotateCw } from "lucide-react";
import { useTranslations } from "next-intl";

import type { AgentRow } from "@/lib/contracts/types";
import { Spinner } from "@/components/ui/spinner";
import { FLEX } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";
import type { PendingAction } from "@/lib/agents/use-agents";

export function RowActions({
  agent,
  pending,
  onResurrect,
}: {
  agent: AgentRow;
  pending: PendingAction | undefined;
  onResurrect: () => void;
}) {
  const t = useTranslations("agentRow");

  if (agent.status === "terminated") {
    return (
      <div className={cn(FLEX, "shrink-0 items-center")}>
        {pending === "resurrecting" ? (
          <ActionSpinner color="text-muted-foreground" />
        ) : (
          <button
            type="button"
            onClick={onResurrect}
            disabled={pending !== undefined}
            className="p-0.5 rounded hover:bg-accent hover:text-foreground text-muted-foreground disabled:opacity-30"
            aria-label={t("resurrectConfirm", { id: agent.agent_id })}
          >
            <RotateCw className="size-3" />
          </button>
        )}
      </div>
    );
  }

  if (pending === "restarting") {
    return (
      <div className={cn(FLEX, "shrink-0 items-center")}>
        <ActionSpinner color="text-muted-foreground" />
      </div>
    );
  }
  if (pending === "terminating") {
    return (
      <div className={cn(FLEX, "shrink-0 items-center")}>
        <ActionSpinner color="text-destructive" />
      </div>
    );
  }
  if (pending === "compacting") {
    return (
      <div className={cn(FLEX, "shrink-0 items-center")}>
        <ActionSpinner color="text-muted-foreground" />
      </div>
    );
  }

  return null;
}

function ActionSpinner({ color }: { color: string }) {
  return (
    <span className="p-0.5 inline-flex items-center justify-center">
      <Spinner className={cn("size-3", color)} />
    </span>
  );
}
