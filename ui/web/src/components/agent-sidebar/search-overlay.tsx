"use client";

import { useStore } from "@/lib/state/store";
import { EyeOff, Search, X } from "lucide-react";
import { useTranslations } from "next-intl";
import { useEffect, useState } from "react";

import { ScrollArea } from "@/components/ui/scroll-area";
import { isExternalAgent, liveConversationAddress, liveConversationLabel, type AgentRow, type ConversationAddress, type LiveConversationLink } from "@/lib/contracts/types";
import { FLEX, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";

import { compareLiveAliases } from "./live-tree";
import { DirectoryControls, useSidebarDirectory } from "./directory";

const SEARCH_DELAY_MS = 200;
const MAX_QUERY_LENGTH = 200;

export function SearchOverlay({
  open,
  onClose,
  searchQuery,
  onSearchQueryChange,
  agents,
  onSelect,
  liveAgents,
  onSelectLive,
}: {
  open: boolean;
  onClose: () => void;
  searchQuery: string;
  onSearchQueryChange: (q: string) => void;
  agents: AgentRow[];
  onSelect: (agent: AgentRow) => void;
  liveAgents?: readonly LiveConversationLink[];
  onSelectLive?: (id: ConversationAddress) => void;
}) {
  const t = useTranslations("sidebar");
  const agentText = useTranslations("agentRow");
  const showHidden = useStore((s) => s.showHiddenLiveAgents);
  const query = searchQuery.trim().slice(0, MAX_QUERY_LENGTH);
  const [settledQuery, setSettledQuery] = useState("");
  useEffect(() => {
    if (!open) return;
    const timer = setTimeout(() => setSettledQuery(query), SEARCH_DELAY_MS);
    return () => clearTimeout(timer);
  }, [open, query]);
  const searching = liveAgents === undefined && open && query !== "" && query === settledQuery;
  const directory = useSidebarDirectory(searching, { query: settledQuery });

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

  const results = query
    ? (searching ? directory.data?.pages.flatMap((page) => page.agents) ?? [] : [])
    : agents.filter((agent) => agent.display_to_user !== false)
      .sort((a, b) => b.agent_id - a.agent_id);
  const term = query.toLowerCase();
  const liveResults = (liveAgents ?? []).filter((agent) =>
    (showHidden || !agent.chat_view?.hidden) &&
    (agent.agent.includes(term) || liveConversationLabel(agent).toLowerCase().includes(term))
  ).sort(compareLiveAliases);
  const reportNoMatch = results.length === 0 && liveResults.length === 0 &&
    (!query || liveAgents !== undefined || (searching && directory.isSuccess));

  return (
    <div className="fixed inset-x-0 top-0 z-50 h-[var(--visual-viewport-height,100dvh)] w-[var(--visual-viewport-width,100%)] pt-[env(safe-area-inset-top)] pl-[env(safe-area-inset-left)] pr-[env(safe-area-inset-right)]">
      {/* Slight dim + click-to-close backdrop */}
      <div
        data-testid="search-overlay-backdrop"
        className="absolute inset-0 bg-black/30"
        onClick={onClose}
        aria-hidden="true"
      />
      <div role="dialog" aria-label={t("searchAgents")} className={cn("relative mx-auto mt-[min(12vh,calc(var(--visual-viewport-height,100dvh)*0.08))] w-[min(30rem,calc(var(--visual-viewport-width,100vw)-2rem))] rounded-lg border border-border bg-background shadow-2xl", OVERFLOW_HIDDEN)}>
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
            placeholder={t("searchPlaceholder")}
            aria-label={t("searchAgent")}
            className="w-full bg-transparent py-2.5 text-base md:pointer-fine:text-sm focus:outline-none placeholder:text-muted-foreground/60"
          />
          {searchQuery && (
            <button
              onClick={() => onSearchQueryChange("")}
              className="relative rounded-sm p-0.5 text-muted-foreground hover:bg-sidebar-accent pointer-coarse:after:absolute pointer-coarse:after:-inset-2"
              aria-label={t("clearSearch")}
            >
              <X className="size-3.5" />
            </button>
          )}
        </div>
        <ScrollArea viewportClassName="max-h-[min(45vh,calc(var(--visual-viewport-height,100dvh)-6rem))]">
          <ul className="py-1">
            {reportNoMatch && (
              <li className="px-3 py-2.5 text-xs text-muted-foreground">
                {query ? t("noMatch", { query }) : t("emptySearch")}
              </li>
            )}
            {results.map((a) => (
              <li key={a.agent_id}>
                <button
                  type="button"
                  data-testid={`overlay-result-${a.agent_id}`}
                  onClick={() => {
                    onSelect(a);
                    onClose();
                  }}
                  className={cn("w-full items-center gap-2 px-3 py-2 text-left font-mono text-xs text-muted-foreground hover:bg-sidebar-accent/60 hover:text-foreground", FLEX)}
                >
                  {/* Same shape as sidebar rows (task #750): `#id · label`, or
                      bare `#id` when there is no label. */}
                  {a.display_to_user === false && (
                    <EyeOff role="img" aria-label={agentText("hidden")} className="size-3 shrink-0 opacity-60" />
                  )}
                  <span className={cn("truncate", a.display_to_user === false && "opacity-65")}>
                    {a.label ? `#${a.agent_id} · ${a.label}` : `#${a.agent_id}`}
                  </span>
                </button>
              </li>
            ))}
            {liveResults.map((agent) => (
              <li key={agent.agent}>
                <button
                  type="button"
                  onClick={() => {
                    onSelectLive?.(liveConversationAddress(agent));
                    onClose();
                  }}
                  className={cn("w-full items-center gap-2 px-3 py-2 text-left font-mono text-xs text-muted-foreground hover:bg-sidebar-accent/60 hover:text-foreground", FLEX)}
                >
                  <span className="truncate">{liveConversationLabel(agent)}</span>
                  {isExternalAgent(agent) && (
                    <span
                      data-testid="external-agent-badge"
                      className="ml-auto shrink-0 rounded bg-sidebar-accent px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground"
                    >
                      {agentText("externalBadge")}
                    </span>
                  )}
                </button>
              </li>
            ))}
          </ul>
          {searching && <DirectoryControls directory={directory} />}
        </ScrollArea>
      </div>
    </div>
  );
}
