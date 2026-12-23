"use client";

import * as Dialog from "@radix-ui/react-dialog";
import { useState } from "react";

import { ScrollArea } from "@/components/ui/scroll-area";
import { nestTargets } from "@/lib/agents/live-tree";
import { liveConversationLabel, type AgentUuid, type LiveConversationLink } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_COL } from "@/lib/layout/layout";

/** Pick the Agent to nest one under; picking it is the whole of it. */
export function NestDialog({ link, agents, onPick, onClose }: {
  link: LiveConversationLink;
  agents: readonly LiveConversationLink[];
  onPick: (under: AgentUuid) => void;
  onClose: () => void;
}) {
  const [query, setQuery] = useState("");
  const term = query.trim().toLowerCase();
  const matches = nestTargets(link.agent, agents).filter((agent) =>
    agent.agent.includes(term) || liveConversationLabel(agent).toLowerCase().includes(term));
  return (
    <Dialog.Root open onOpenChange={(open) => { if (!open) onClose(); }}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/50" />
        <Dialog.Content
          aria-describedby={undefined}
          className={cn("fixed left-1/2 top-[calc(var(--visual-viewport-height,100dvh)/2)] z-50 max-h-[calc(var(--visual-viewport-height,100dvh)-2rem)] w-[min(26rem,calc(100vw-2rem))] -translate-x-1/2 -translate-y-1/2 gap-3 rounded-xl border border-border bg-card p-4 text-card-foreground shadow-lg", FLEX, FLEX_COL)}
        >
          <Dialog.Title className="break-words text-sm font-medium">{`Nest ${liveConversationLabel(link)} under`}</Dialog.Title>
          <input
            autoFocus
            type="search"
            aria-label="Search agent"
            autoComplete="off"
            spellCheck={false}
            data-1p-ignore=""
            data-lpignore="true"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder={"Search agent…"}
            className="w-full rounded-md border border-border bg-transparent px-2.5 py-1.5 text-sm outline-none focus-visible:ring-1 focus-visible:ring-ring"
          />
          <ScrollArea className="max-h-72 overflow-y-auto">
            {matches.length === 0 ? (
              <p className="px-2 py-1 text-xs text-muted-foreground">No matching agent.</p>
            ) : (
              <ul>
                {matches.map((agent) => (
                  <li key={agent.agent}>
                    <button
                      type="button"
                      className="w-full truncate rounded-md px-2 py-1 text-left text-sm hover:bg-muted focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                      onClick={() => { onPick(agent.agent); onClose(); }}
                    >
                      {liveConversationLabel(agent)}
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </ScrollArea>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
