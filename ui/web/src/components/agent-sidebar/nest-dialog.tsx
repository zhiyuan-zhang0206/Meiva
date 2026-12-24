"use client";

import * as Dialog from "@radix-ui/react-dialog";
import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";

import { AgentRow, AgentRowName } from "@/components/agents/agent-row";
import { ScrollArea } from "@/components/ui/scroll-area";
import { nestTargets } from "@/lib/agents/live-tree";
import { isAgentWorking, liveConversationLabel, type AgentUuid, type LiveConversationLink } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, FLEX_COL, MIN_H_0 } from "@/lib/layout/layout";
import { STATUS_WORKING } from "@/lib/shared-copy";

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
  // The row Enter picks. The list is live, so it can end before a remembered position.
  const [cursor, setCursor] = useState(0);
  const active = Math.min(cursor, matches.length - 1);
  const listId = useId();
  const optionId = (index: number) => `${listId}-${index}`;
  const listRef = useRef<HTMLUListElement | null>(null);
  useEffect(() => {
    const row = listRef.current?.children.item(active);
    if (row && typeof row.scrollIntoView === "function") row.scrollIntoView({ block: "nearest" });
  }, [active, term]);

  function pick(under: AgentUuid) {
    onPick(under);
    onClose();
  }

  function onSearchKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.nativeEvent.isComposing || matches.length === 0) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const step = event.key === "ArrowDown" ? 1 : -1;
      setCursor((active + step + matches.length) % matches.length);
    } else if (event.key === "Enter") {
      event.preventDefault();
      pick(matches[active].agent);
    }
  }
  return (
    <Dialog.Root open onOpenChange={(open) => { if (!open) onClose(); }}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/50" />
        <Dialog.Content
          aria-describedby={undefined}
          className={cn("fixed left-1/2 top-[calc(var(--visual-viewport-height,100dvh)/2)] z-50 h-[min(28rem,calc(var(--visual-viewport-height,100dvh)-2rem))] w-[min(26rem,calc(100vw-2rem))] -translate-x-1/2 -translate-y-1/2 gap-3 rounded-xl border border-border bg-card p-4 text-card-foreground shadow-lg", FLEX, FLEX_COL)}
        >
          <Dialog.Title className="break-words text-sm font-medium">{`Nest ${liveConversationLabel(link)} under`}</Dialog.Title>
          <input
            autoFocus
            type="search"
            role="combobox"
            aria-expanded
            aria-controls={listId}
            aria-activedescendant={matches.length > 0 ? optionId(active) : undefined}
            aria-label="Search agent"
            autoComplete="off"
            spellCheck={false}
            data-1p-ignore=""
            data-lpignore="true"
            value={query}
            onChange={(event) => {
              setQuery(event.target.value);
              setCursor(0);
            }}
            onKeyDown={onSearchKeyDown}
            placeholder={"Search agent…"}
            className="w-full rounded-md border border-border bg-transparent px-2.5 py-1.5 text-sm outline-none focus-visible:ring-1 focus-visible:ring-ring"
          />
          <ScrollArea className={cn(FLEX_1, MIN_H_0)} scrollbarClassName="opacity-100">
            {matches.length === 0 && <p className="px-2 py-1 text-xs text-muted-foreground">No matching agent.</p>}
            <ul ref={listRef} id={listId} role="listbox" aria-label="Agents" className="pr-2.5 [--agent-row-surface:var(--card)]">
              {matches.map((agent, index) => (
                <li key={agent.agent} role="presentation">
                  <AgentRow
                    id={optionId(index)}
                    role="option"
                    aria-selected={index === active}
                    depth={0}
                    active={index === active}
                    working={isAgentWorking(agent)}
                    onClick={() => pick(agent.agent)}
                  >
                    <AgentRowName state={isAgentWorking(agent) ? STATUS_WORKING : null}>
                      {liveConversationLabel(agent)}
                    </AgentRowName>
                  </AgentRow>
                </li>
              ))}
            </ul>
          </ScrollArea>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
