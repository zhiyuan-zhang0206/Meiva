import type { ComponentProps } from "react";

import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";

// One app-level notice: a row of the block that `Providers` keeps at the foot of the page.
export function AppNotice({ className, ...props }: ComponentProps<"div">) {
  return (
    <div
      className={cn(
        "shrink-0 items-center justify-between gap-3 border-t border-border bg-muted/40 px-4 py-2 text-sm text-foreground",
        FLEX,
        className,
      )}
      {...props}
    />
  );
}
