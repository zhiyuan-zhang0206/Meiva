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
  Eye,
  FileText,
  Info,
  Mail,
  Paperclip,
  Settings,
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

function systemInboundMeta(source: string | null): {
  readonly icon: LucideIcon;
  readonly title: string;
} {
  const s = source ?? "";
  if (s === "shell" || s.startsWith("shell:")) {
    return { icon: Terminal, title: "Shell" };
  }
  if (s === "watcher" || s.startsWith("watcher:")) {
    return { icon: Eye, title: "Watcher" };
  }
  if (s === "schedule" || s.startsWith("schedule:")) {
    return { icon: Clock, title: "Schedule" };
  }
  return { icon: Info, title: "System" };
}

export function inboundChatAuthor(
  item: BackendTimelineItem,
  roster?: Parameters<typeof inboundAgentSender>[1],
): string | null {
  if (item.kind !== "inbound_chat") return null;
  const kind = inboundKind(item.source);
  if (kind === "human") return "Human";
  if (kind === "agent") {
    const { id, label, alias } = inboundAgentSender(item.source ?? "", roster);
    if (label) return alias ? `${label} (#${alias})` : label;
    const displayId = alias ? `#${alias}` : id;
    return `Agent ${displayId}`;
  }
  if (kind === "external_agent") {
    return `External agent ${externalAgentName(item.source ?? "")}`;
  }
  return null;
}

export function messageCardConfig(
  item: BackendTimelineItem, roster?: Parameters<typeof inboundAgentSender>[1],
): CardConfig | null {
  switch (item.kind) {
    case "system_prompt":
      return {
        rich: null,
        icon: Settings,
        title: "System prompt",
        fixedDefault: false,
        showTimestamp: false,
        copy: false,
      };
    case "agent_reasoning":
      return {
        rich: "reasoning",
        icon: Sparkles,
        title: null,
        fixedDefault: false,
        showTimestamp: true,
        copy: false,
      };
    case "agent_code":
      return {
        rich: "code",
        icon: toolCallIcon(item.source),
        title: null,
        fixedDefault: false,
        showTimestamp: false,
        copy: false,
      };
    case "code_output":
      return {
        rich: "output",
        icon: Terminal,
        title: null,
        fixedDefault: false,
        showTimestamp: true,
        copy: false,
      };
    case "agent_chat": {
      return {
        rich: null,
        icon: Bot,
        title: agentChatTitle(item),
        fixedDefault: true,
        showTimestamp: true,
        copy: true,
      };
    }
    case "attach":
      return {
        rich: null,
        icon: Paperclip,
        title: "Attached files",
        fixedDefault: false,
        showTimestamp: true,
        copy: false,
      };
    case "inbound_chat": {
      const kind = inboundKind(item.source);
      if (kind === "agent") {
        const { id, label, alias } = inboundAgentSender(item.source ?? "", roster);
        const displayId = alias ? `#${alias}` : id;
        const sender = label ? (alias ? `${label} (#${alias})` : label) : `Agent ${displayId}`;
        return {
          rich: null,
          icon: Mail,
          title: `Message from ${sender}`,
          fixedDefault: false,
          showTimestamp: true,
          copy: true,
        };
      }
      if (kind === "external_agent") {
        const name = externalAgentName(item.source ?? "");
        return {
          rich: null,
          icon: Mail,
          title: `Message from external agent ${name}`,
          fixedDefault: false,
          showTimestamp: true,
          copy: true,
        };
      }
      if (kind === "human") {
        return {
          rich: null,
          icon: User,
          title: "Human",
          fixedDefault: true,
          showTimestamp: true,
          copy: true,
        };
      }
      const meta = systemInboundMeta(item.source);
      return {
        rich: null,
        icon: meta.icon,
        title: meta.title,
        fixedDefault: false,
        showTimestamp: true,
        copy: false,
      };
    }
    case "inbound_compact_summary":
      return {
        rich: null,
        icon: FileText,
        title: "Compact summary",
        fixedDefault: false,
        showTimestamp: true,
        copy: false,
      };
    case "inbound_compact_request":
      return {
        rich: null,
        icon: FileText,
        title: "Compact request",
        fixedDefault: false,
        showTimestamp: true,
        copy: false,
      };
    case "system_marker": {
      if (isSilentMarker(item.source, item.payload)) return null;
      const cls = classifyMarker(item.source, item.payload);
      const v = markerVisual(cls);
      return {
        rich: null,
        icon: v.icon,
        title: v.title,
        fixedDefault: false,
        showTimestamp: item.show_timestamp,
        copy: false,
        ownQuoteBody: cls.kind === "error" || cls.kind === "unrecognized",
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
