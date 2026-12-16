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
import { useTranslations } from "next-intl";
import { memo, useContext, type ReactNode } from "react";

import { usePythonCodeHighlighter } from "@/components/content/python-code";
import { isAgentUuid, type BackendTimelineItem } from "@/lib/contracts/types";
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
  readonly titleKey?: string;
  readonly titleValues?: Record<string, string | number>;
  // meiva:note
  // Default body visibility within an opened TurnBlock, live or settled alike (user ruling
  // 2026-11-22): only the agent's text output (`agent_chat`) opens by default; every other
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
  readonly titleKey: string;
} {
  const s = source ?? "";
  if (s === "shell" || s.startsWith("shell:")) {
    return { icon: Terminal, title: "Shell", titleKey: "timeline.inboundShell" };
  }
  if (s === "watcher" || s.startsWith("watcher:")) {
    return { icon: Eye, title: "Watcher", titleKey: "timeline.inboundWatcher" };
  }
  if (s === "schedule" || s.startsWith("schedule:")) {
    return { icon: Clock, title: "Schedule", titleKey: "timeline.inboundSchedule" };
  }
  return { icon: Info, title: "System", titleKey: "timeline.system" };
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
    const unknown = !alias && isAgentUuid(id);
    return unknown ? "Agent" : `Agent ${displayId}`;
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
        titleKey: "timeline.systemPrompt",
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
      const chatTitle = agentChatTitle(item);
      return {
        rich: null,
        icon: Bot,
        title: chatTitle.title,
        titleKey: `timeline.${chatTitle.titleKey}`,
        titleValues: chatTitle.titleValues,
        fixedDefault: true,
        showTimestamp: true,
        copy: true,
      };
    }
    case "attach":
      return {
        rich: null,
        icon: Paperclip,
        title: null,
        titleKey: "timeline.attachedFiles",
        fixedDefault: false,
        showTimestamp: true,
        copy: false,
      };
    case "inbound_chat": {
      const kind = inboundKind(item.source);
      if (kind === "agent") {
        const { id, label, alias } = inboundAgentSender(item.source ?? "", roster);
        const displayId = alias ? `#${alias}` : id;
        const unknown = !alias && !label && isAgentUuid(id);
        if (unknown) {
          return {
            rich: null,
            icon: Mail,
            title: "Message from another agent",
            titleKey: "timeline.unknownAgent",
            fixedDefault: false,
            showTimestamp: true,
            copy: true,
          };
        }
        const sender = label ? (alias ? `${label} (#${alias})` : label) : `Agent ${displayId}`;
        return {
          rich: null,
          icon: Mail,
          title: `Message from ${sender}`,
          titleKey: "timeline.agent",
          titleValues: { sender },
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
          titleKey: "timeline.externalAgent",
          titleValues: { name },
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
          titleKey: "timeline.human",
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
        titleKey: meta.titleKey,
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
        titleKey: "timeline.compactSummary",
        fixedDefault: false,
        showTimestamp: true,
        copy: false,
      };
    case "inbound_compact_request":
      return {
        rich: null,
        icon: FileText,
        title: "Compact request",
        titleKey: "timeline.compactRequest",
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
        titleKey: v.titleKey ? `markers.${v.titleKey}` : undefined,
        titleValues: v.titleValues,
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

function cardTitle(config: CardConfig, t: ReturnType<typeof useTranslations>): string {
  if (!config.titleKey) return config.title ?? "";
  const suffixKey = config.titleValues?.suffixKey;
  // meiva:note
  // Always supply `suffix` (empty string when unset) so next-intl never falls back
  // to rendering the raw "timeline.agentChat" key on plain agent_chat items.
  const values = suffixKey
    ? { ...config.titleValues, suffix: t(suffixKey as Parameters<typeof t>[0]) }
    : { ...config.titleValues, suffix: "" };
  return t(config.titleKey as Parameters<typeof t>[0], values);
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
  const t = useTranslations();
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
              <span className={DISCLOSURE_TITLE_CLS}>{cardTitle(config, t)}</span>
            </>
          )}
          <DisclosureChevron expanded={expanded} />
        </span>
      </button>
    </div>
  );
});
