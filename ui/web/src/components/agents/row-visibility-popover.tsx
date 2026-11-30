import * as Popover from "@radix-ui/react-popover";
import { Ellipsis, Eye, EyeOff } from "lucide-react";

import { cn } from "@/lib/format/utils";
import { FLEX } from "@/lib/layout/layout";

export function RowVisibilityPopover({ title, actionLabel, visible, onVisibility, onOpen }: {
  title: string;
  actionLabel: string;
  visible: boolean;
  onVisibility: () => void;
  onOpen: () => void;
}) {
  const Icon = visible ? EyeOff : Eye;
  return (
    <Popover.Root onOpenChange={(open) => { if (open) onOpen(); }}>
      <Popover.Trigger asChild>
        <button
          type="button"
          aria-label={title}
          className="grid size-5 shrink-0 place-items-center rounded text-muted-foreground opacity-0 hover:bg-sidebar-accent hover:text-foreground group-hover:opacity-100 group-focus-within:opacity-100 data-[state=open]:opacity-100 pointer-coarse:opacity-100"
        >
          <Ellipsis aria-hidden className="size-3.5" />
        </button>
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content aria-label={title} align="end" sideOffset={4} className="z-[60] rounded-md border border-border bg-popover p-1 text-popover-foreground shadow-md">
          <Popover.Close asChild>
            <button
              type="button"
              onClick={onVisibility}
              className={cn(FLEX, "w-full items-center gap-2 rounded-sm px-2 py-1.5 text-sm outline-none hover:bg-accent focus:bg-accent")}
            >
              <Icon aria-hidden className="size-4 text-muted-foreground" />
              {actionLabel}
            </button>
          </Popover.Close>
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}
