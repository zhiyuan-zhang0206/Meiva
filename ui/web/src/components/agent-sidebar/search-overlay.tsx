"use client";

import { useShowHiddenAgents } from "@/lib/agents/show-hidden";
import { Search, X } from "lucide-react";
import { useEffect } from "react";

import { ScrollArea } from "@/components/ui/scroll-area";
import { liveConversationLabel, type ConversationAddress, type LiveConversationLink } from "@/lib/contracts/types";
import { FLEX, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";

import { compareNewestFirst } from "@/lib/agents/live-tree";
import { useSelectLiveRow } from "./live-tree";
import { SEARCH_AGENTS } from "@/lib/shared-copy";

const MAX_QUERY_LENGTH = 200;

export function SearchOverlay({
  open,
  onClose,
  searchQuery,
  onSearchQueryChange,
  liveAgents,
  onSelectLive,
}: {
  open: boolean;
  onClose: () => void;
  searchQuery: string;
  onSearchQueryChange: (q: string) => void;
  liveAgents?: readonly LiveConversationLink[];
  onSelectLive?: (id: ConversationAddress) => void;
}) {
  const [showHidden] = useShowHiddenAgents();
  const selectLiveRow = useSelectLiveRow();
  const query = searchQuery.trim().slice(0, MAX_QUERY_LENGTH);

  // Esc closes the overlay.
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;

  const term = query.toLowerCase();
  const liveResults = (liveAgents ?? []).filter((agent) =>
    (showHidden || !agent.chat_view?.hidden) &&
    (agent.agent.includes(term) || liveConversationLabel(agent).toLowerCase().includes(term))
  ).sort(compareNewestFirst);
  const reportNoMatch = liveResults.length === 0;

  return (
    <div className="fixed inset-x-0 top-0 z-50 h-[var(--visual-viewport-height,100dvh)] w-[var(--visual-viewport-width,100%)] pt-[env(safe-area-inset-top)] pl-[env(safe-area-inset-left)] pr-[env(safe-area-inset-right)]">
      {/* Slight dim + click-to-close backdrop */}
      <div
        data-testid="search-overlay-backdrop"
        className="absolute inset-0 bg-black/30"
        onClick={onClose}
        aria-hidden="true"
      />
      <div role="dialog" aria-label={SEARCH_AGENTS} className={cn("relative mx-auto mt-[min(12vh,calc(var(--visual-viewport-height,100dvh)*0.08))] w-[min(30rem,calc(var(--visual-viewport-width,100vw)-2rem))] rounded-lg border border-border bg-background shadow-2xl", OVERFLOW_HIDDEN)}>
        <div className={cn("items-center gap-2 border-b border-border px-3", FLEX)}>
          <Search className="size-4 shrink-0 text-muted-foreground" />
          <input
            autoFocus
            type="search"
            autoComplete="off"
            autoCorrect="off"
            autoCapitalize="none"
            spellCheck={false}
            enterKeyHint="search"
            data-form-type="other"
            data-1p-ignore=""
            data-lpignore="true"
            maxLength={MAX_QUERY_LENGTH}
            value={searchQuery}
            onChange={(e) => onSearchQueryChange(e.target.value)}
            placeholder={"Search agent…"}
            aria-label={"Search agent"}
            className="w-full bg-transparent py-2.5 text-base md:pointer-fine:text-sm focus:outline-none placeholder:text-muted-foreground/60"
          />
          {searchQuery && (
            <button
              onClick={() => onSearchQueryChange("")}
              className="relative rounded-sm p-0.5 text-muted-foreground hover:bg-sidebar-accent pointer-coarse:after:absolute pointer-coarse:after:-inset-2"
              aria-label={"Clear search"}
            >
              <X className="size-3.5" />
            </button>
          )}
        </div>
        <ScrollArea viewportClassName="max-h-[min(45vh,calc(var(--visual-viewport-height,100dvh)-6rem))]">
          <ul className="py-1">
            {reportNoMatch && (
              <li className="px-3 py-2.5 text-xs text-muted-foreground">
                {query ? `No agents match “${query}”` : "No visible agents. Search by label or ID."}
              </li>
            )}
            {liveResults.map((agent) => (
              <li key={agent.agent}>
                <button
                  type="button"
                  onClick={() => {
                    selectLiveRow(agent, (address) => {
                      onSelectLive?.(address);
                    });
                    onClose();
                  }}
                  className={cn("w-full items-center gap-2 px-3 py-2 text-left font-mono text-xs text-muted-foreground hover:bg-sidebar-accent/60 hover:text-foreground", FLEX)}
                >
                  <span className="truncate">{liveConversationLabel(agent)}</span>
                </button>
              </li>
            ))}
          </ul>
        </ScrollArea>
      </div>
    </div>
  );
}
