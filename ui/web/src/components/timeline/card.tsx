"use client";

// meiva:note
// Per-kind metadata and secondary step shell for the timeline. Primary messages
// (human inbound_chat and user-facing agent_chat) render directly in TimelineRow
// as a right-aligned user bubble and unboxed canvas Markdown prose respectively,
// while secondary work items inside TurnBlocks render through borderless
// MessageCard + CardHeader (icon, title or summary, and inline chevron).
// meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md

import {
  Bot,
  Clock,
  Sparkles,
  Terminal,
  User,
  type LucideIcon,
} from "lucide-react";
import { memo, useContext, type ReactNode } from "react";

import { usePythonCodeHighlighter } from "@/components/content/python-code";
import type { BackendTimelineItem } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";

import { markerVisual } from "./markers";
import { resolveSystemNoteVisual } from "./model/note-registry";
import { classifyMarker, isSilentMarker } from "./model/marker-classify";
import { inboundKind } from "./model/runs";
import { externalAgentName, inboundAgentSender } from "@/lib/format/inbound-source";
import { isLiveCode, isLiveExecution, isLiveReasoning, LiveClockGate, useNow } from "./model/reasoning-clock";
import {
  CARD_STICKY_TOP_CLASS,
  CARD_STICKY_TOP_MASK_CLASS,
  FLEX,
  MIN_W_0,
} from "@/lib/layout/layout";
import { agentChatTitle, DisclosureChevron, DISCLOSURE_TITLE_CLS, Summary, toolCallIcon } from "./view/card-summary/card-summary";

export type SummaryKind = "reasoning" | "code" | "output";

export interface CardConfig {
  readonly rich: SummaryKind | null;
  readonly icon: LucideIcon | null;
  readonly title: string | null;
  // meiva:note


  // secondary card (attach, system inbound, notes, memory, lifecycle, notices, errors)
  // starts collapsed.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
  readonly fixedDefault: boolean;
  // meiva:note
  // Whether the card stamps the item's timestamp in its right-aligned hover footer.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md
  readonly showTimestamp: boolean;
  // meiva:note
  // Explicit per-kind Copy whitelist: only human/agent inbound_chat and agent_chat
  // offer Copy; machinery kinds (thinking, tool calls/output, system prompt,
  // attach, system notes) offer none.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md
  readonly copy: boolean;
  readonly ownQuoteBody?: boolean;
}

export function inboundChatAuthor(
  item: BackendTimelineItem,
  roster?: Parameters<typeof inboundAgentSender>[1],
): string | null {
  if (item.kind === "user_message") return "Human";
  if (item.kind === "system_note" && item.note_type === "peer_message") {
    const kind = inboundKind(item.source);
    if (kind === "agent") {
      const { id, label, alias } = inboundAgentSender(item.source ?? "", roster);
      if (label) return alias ? `${label} (#${alias})` : label;
      return `Agent ${alias ? `#${alias}` : id}`;
    }
    if (kind === "external_agent") {
      return `External agent ${externalAgentName(item.source ?? "")}`;
    }
    return item.input_sender_label ?? item.source ?? "Peer";
  }
  return null;
}

export function messageCardConfig(
  item: BackendTimelineItem, _roster?: Parameters<typeof inboundAgentSender>[1],
): CardConfig | null {
  switch (item.kind) {
    case "reasoning":
      return {
        rich: "reasoning",
        icon: Sparkles,
        title: null,
        fixedDefault: false,
        showTimestamp: true,
        copy: false,
      };
    case "tool_call":
      return {
        rich: "code",
        icon: toolCallIcon(item.tool_name ?? item.source),
        title: null,
        fixedDefault: false,
        showTimestamp: false,
        copy: false,
      };
    case "tool_call_output":
      return {
        rich: "output",
        icon: Terminal,
        title: null,
        fixedDefault: false,
        showTimestamp: true,
        copy: false,
      };
    case "assistant_message":
      return {
        rich: null,
        icon: Bot,
        title: agentChatTitle(item),
        fixedDefault: true,
        showTimestamp: true,
        copy: true,
      };
    case "user_message":
      return {
        rich: null,
        icon: User,
        title: "Human",
        fixedDefault: true,
        showTimestamp: true,
        copy: true,
      };
    case "system_note": {
      if (item.note_type && item.note_type !== "platform_notice") {
        const visual = resolveSystemNoteVisual(item);
        return {
          rich: null,
          icon: visual.icon,
          title: visual.title,
          fixedDefault: false,
          showTimestamp: item.show_timestamp,
          copy: item.note_type === "peer_message",
        };
      }
      if (isSilentMarker(item.source, item.payload)) return null;
      const cls = classifyMarker(item.source, item.payload);
      if (cls.kind === "unrecognized") {
        const visual = resolveSystemNoteVisual(item);
        return {
          rich: null,
          icon: visual.icon,
          title: visual.title,
          fixedDefault: false,
          showTimestamp: item.show_timestamp,
          copy: false,
        };
      }
      const v = markerVisual(cls);
      return {
        rich: null,
        icon: v.icon,
        title: v.title,
        fixedDefault: false,
        showTimestamp: item.show_timestamp,
        copy: false,
        ownQuoteBody: cls.kind === "error",
      };
    }
  }
  const _exhaustive: never = item.kind;
  console.warn("[timeline] messageCardConfig: unknown item kind", _exhaustive);
  return null;
}

// meiva:note
// Hover chrome (timestamp + Copy) sits in the 20px block-to-block gap below
// primary messages (`.timeline-item` 1rem bottom padding + -1rem margin hand-back
// in globals.css), right-aligned for both human bubbles and agent prose, and
// stays invisible/click-through until hovered, focused, or touch-revealed.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md
export const CARD_FOOTER_CLS = cn(
  "absolute bottom-0 right-1 z-10 h-4 pt-1 items-center justify-end gap-1.5 whitespace-nowrap sm:right-1.5",
  "pointer-events-none opacity-0 transition-opacity duration-150 motion-reduce:transition-none",
  "group-hover/msgcard:pointer-events-auto group-hover/msgcard:opacity-100",
  "group-focus-within/msgcard:pointer-events-auto group-focus-within/msgcard:opacity-100",
  FLEX,
);

export function MessageCard({
  children,
}: {
  config?: CardConfig;
  children: ReactNode;
}) {
  return <div className="relative rounded-md">{children}</div>;
}

export function QueuedBadge({ className }: { readonly className?: string }) {
  return (
    <span
      data-testid="queued-message"
      className={cn(
        "inline-flex shrink-0 items-center gap-1 rounded-full border border-border bg-muted/40 px-2 py-0.5 text-[11px] text-muted-foreground",
        className,
      )}
    >
      <Clock aria-hidden="true" className="size-3" />
      Queued
    </span>
  );
}

function cardTitle(config: CardConfig): string {
  return config.title ?? "";
}

export const CardHeader = memo(function CardHeader({
  item,
  config,
  expanded,
  onToggle,
}: {
  item: BackendTimelineItem;
  config: CardConfig;
  expanded: boolean;
  onToggle: () => void;
}) {
  const gate = useContext(LiveClockGate);
  const live = gate && (isLiveReasoning(item) || isLiveCode(item) || isLiveExecution(item));
  const now = useNow(live);
  const Icon = config.icon;
  const highlighter = usePythonCodeHighlighter();

  return (
    <div
      data-card-header
      data-expanded={expanded}
      className={cn(
        expanded && cn(
          "sticky z-10 bg-background rounded-none pb-0.5",
          CARD_STICKY_TOP_CLASS,
          CARD_STICKY_TOP_MASK_CLASS,
        ),
      )}
    >
      <button
        type="button"
        onClick={onToggle}
        onPointerEnter={() => void highlighter.preload()}
        onFocus={() => void highlighter.preload()}
        className={cn("group/disclosure w-fit max-w-full cursor-pointer flex-wrap items-center gap-1.5 rounded-md px-1 py-1 text-left font-mono text-[11px] text-muted-foreground select-none", FLEX)}
        aria-expanded={expanded}
        data-testid="card-toggle"
        data-expanded={expanded}
      >
        <span className={cn("items-center gap-1.5", FLEX, MIN_W_0)}>
          {config.rich ? <Summary item={item} now={now} live={live} /> : (
            <>
              {Icon ? <Icon className="size-3.5 shrink-0 opacity-80" /> : null}
              <span className={DISCLOSURE_TITLE_CLS}>{cardTitle(config)}</span>
            </>
          )}
          {item.queued ? <QueuedBadge /> : null}
          <DisclosureChevron expanded={expanded} />
        </span>
      </button>
    </div>
  );
});
