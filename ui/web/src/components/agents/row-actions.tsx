import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";
import type { PendingAction } from "@/lib/agents/use-agents";

export function RowActions({ pending }: { pending: PendingAction | undefined }) {
  if (!pending) return null;

  return (
    <div className={cn(FLEX, "shrink-0 items-center")}>
      <span className="p-0.5 inline-flex items-center justify-center">
        <Spinner className="size-3 text-muted-foreground" />
      </span>
    </div>
  );
}
