"use client";

import * as Popover from "@radix-ui/react-popover";
import { Check, CircleX, LoaderCircle } from "lucide-react";
import { useTranslations } from "next-intl";
import { memo, useContext, useCallback, useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";

import { cn } from "@/lib/format/utils";
import { FLEX, MIN_W_0 } from "@/lib/layout/layout";

import type { BackendTimelineItem } from "@/lib/contracts/types";

import { useBrowser } from "@/lib/browser/browser-provider";
import { QuoteCard, QuoteTarget } from "./view/quote/quote";
import { isChatQuote } from "@/lib/contracts/types";

import { CopyButton } from "./buttons";
import { ItemTimestamp } from "./timestamp";
import {
  CARD_FOOTER_CLS,
  type CardConfig,
  CardHeader,
  MessageCard,
  messageCardConfig,
} from "./card";
import { copyPayloadFor, ItemView } from "./item";
import { ItemErrorBoundary } from "./item-error-boundary";
import { inboundKind, isRenderedKind, isSilentTimelineItem } from "./model/runs";

// meiva:note
// How long a touch keeps the chrome band up: long enough to read the time and
// reach Copy, short enough that it is gone before the next message is read.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md
const TOUCH_REVEAL_MS = 6000;

// meiva:note
// Per-item card-config WeakMap cache keyed on item reference so unchanged rows
// receive a reference-stable CardConfig across streaming commits and preserve
// TimelineRow's memo.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/streaming-rows.md
const configCache = new WeakMap<BackendTimelineItem, CardConfig | null>();
export function cardConfigFor(item: BackendTimelineItem): CardConfig | null {
  if (configCache.has(item)) return configCache.get(item) ?? null;
  const config = messageCardConfig(item);
  configCache.set(item, config);
  return config;
}

function OwnerWorkRow({ name, step }: {
  name: string;
  step: NonNullable<BackendTimelineItem["ownerWorkStep"]>;
}) {
  const t = useTranslations("timeline");
  const label = step.status === "running" ? t(step.active ? "workStepRunning" : "workStepStarted")
    : step.status === "completed" ? t("workStepCompleted") : t("workStepFailed");
  const Icon = step.status === "running" ? LoaderCircle : step.status === "completed" ? Check : CircleX;
  return (
    <div
      title={label}
      data-work-step-status={step.status}
      className={cn(FLEX, MIN_W_0, "items-start gap-1.5 py-0.5 text-[12.5px] leading-relaxed text-muted-foreground")}
    >
      <Icon aria-hidden="true" className={cn("mt-0.5 size-3.5 shrink-0",
        step.status === "running" && step.active && "motion-safe:animate-spin",
        step.status === "failed" && "text-destructive")} />
      <span className="break-all">{name}</span>
      <span className="sr-only">{label}</span>
    </div>
  );
}

function MessageDeliveryFailure() {
  const t = useTranslations("timeline");
  const detail = t("messageNotSubmittedDetail");
  return (
    <Popover.Root>
      <Popover.Trigger asChild>
        <button
          type="button"
          aria-label={t("messageNotSubmitted")}
          title={detail}
          className="mr-1 inline-flex size-11 shrink-0 items-center justify-center self-start rounded-md text-destructive hover:bg-destructive/10 focus-visible:outline-2 focus-visible:outline-ring"
        >
          <CircleX aria-hidden="true" className="size-4" />
        </button>
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content
          aria-label={t("messageNotSubmitted")}
          side="top"
          align="start"
          sideOffset={4}
          collisionPadding={8}
          className="z-50 max-w-64 rounded-md border border-destructive/40 bg-popover px-3 py-2 text-xs text-destructive shadow-md"
        >
          {detail}
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}

// meiva:note
// Memoized timeline row renderer: primary human messages render as right-aligned
// bubbles, user-facing agent_chat renders as unboxed canvas Markdown prose (both
// sharing right-aligned CARD_FOOTER_CLS below the block), and every rendered
// secondary item (including all non-silent system_marker kinds) renders as a
// collapsible MessageCard row inside TurnBlocks.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/timeline-view.md
export const TimelineRow = memo(function TimelineRow({
  item,
  config,
  streaming,
  expanded,
  copyable,
  onToggle,
  timelineSource = "canonical",
  displayRank,
}: {
  item: BackendTimelineItem;
  config: CardConfig | null;
  streaming: boolean;
  expanded: boolean;
  // meiva:note
  // True when a secondary item's body is expanded and settled; combined with
  // config.copy to gate the inline Copy button on secondary message cards.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md
  copyable: boolean;
  onToggle: (id: string, currentlyExpanded: boolean) => void;
  timelineSource?: "buffer" | "canonical";
  displayRank?: number;
}) {
  const browser = useBrowser();
  const quoteTarget = useContext(QuoteTarget);
  const rowRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (quoteTarget?.itemId === item.item_id && rowRef.current) browser.view.highlight(rowRef.current);
  }, [quoteTarget, item.item_id, browser]);
  const handleToggle = useCallback(
    () => onToggle(item.item_id, expanded),
    [onToggle, item.item_id, expanded],
  );

  // meiva:note
  // Coarse touch pointers lack hover, so touching a primary message or copyable
  // secondary card reveals its chrome band temporarily and hides it again after TOUCH_REVEAL_MS.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md
  const [touchRevealed, setTouchRevealed] = useState(false);
  const revealTimer = useRef<number | null>(null);
  const revealForTouch = useCallback((event: ReactPointerEvent) => {
    if (event.pointerType === "mouse") return;
    setTouchRevealed(true);
    if (revealTimer.current !== null) window.clearTimeout(revealTimer.current);
    revealTimer.current = window.setTimeout(() => {
      setTouchRevealed(false);
      revealTimer.current = null;
    }, TOUCH_REVEAL_MS);
  }, []);
  useEffect(() => {
    return () => {
      if (revealTimer.current !== null) window.clearTimeout(revealTimer.current);
    };
  }, []);

  if (!isRenderedKind(item.kind)) {
    console.warn("[timeline] TimelineRow: unknown item kind", item.kind);
  }
  if (isSilentTimelineItem(item)) {
    return null;
  }

  if (item.ownerWorkStep) {
    return (
      <div ref={rowRef} data-item-id={item.item_id} data-timeline-source={timelineSource} data-display-rank={displayRank} className="timeline-item">
        <OwnerWorkRow name={item.payload} step={item.ownerWorkStep} />
      </div>
    );
  }

  if (config === null) {
    return (
      <div ref={rowRef} data-item-id={item.item_id} data-timeline-source={timelineSource} data-display-rank={displayRank} aria-live="off" className="timeline-item">
        <ItemErrorBoundary resetKey={item.payload}>
          <ItemView item={item} streaming={streaming} />
        </ItemErrorBoundary>
      </div>
    );
  }

  // meiva:note
  // Top-level primary messages (human inbound_chat bubble + user-facing agent_chat
  // canvas prose) and expanded copyable secondary message cards inside TurnBlocks
  // (inter-agent / external-agent inbound_chat and non-user-facing agent_chat)
  // share the same borderless right-aligned CARD_FOOTER_CLS hover chrome band
  // carrying the timestamp and Copy. Non-message secondary work items omit it.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md
  const isHumanBubble =
    item.kind === "inbound_chat" && inboundKind(item.source) === "human";
  const isAgentProse =
    item.kind === "agent_chat" && item.user_facing !== false;
  const isPrimaryMessage = isHumanBubble || isAgentProse;
  const showExpandedBody =
    expanded && !(item.kind === "agent_reasoning" && item.payload === "" && !item.interrupted);
  const isSecondaryMessage = !isPrimaryMessage && config.copy;

  const stamp =
    (isPrimaryMessage || (isSecondaryMessage && showExpandedBody)) &&
    config.showTimestamp &&
    item.created_at ? (
      <ItemTimestamp iso={item.created_at} />
    ) : null;
  const canCopy = (isPrimaryMessage ? !item.partial : copyable) && config.copy;
  const quote = "quote" in item && isChatQuote(item.quote) ? item.quote : null;
  const copy = canCopy ? <CopyButton text={copyPayloadFor(item)} compact /> : null;
  const primaryFooter = isPrimaryMessage && (stamp ?? copy) ? <>{stamp}{copy}</> : null;
  const secondaryFooter =
    isSecondaryMessage && showExpandedBody && (stamp ?? copy) ? <>{stamp}{copy}</> : null;

  if (isHumanBubble) {
    return (
      <div
        ref={rowRef}
        data-item-id={item.item_id}
        data-timeline-source={timelineSource}
        data-display-rank={displayRank}
        data-message-role="user"
        aria-live="off"
        className="timeline-item"
      >
        <div className={cn("justify-end", FLEX, MIN_W_0)}>
          {item.ownerSendNotSubmitted && <MessageDeliveryFailure />}
          <div
            data-testid="user-message-hover-scope"
            className={cn(
              "relative w-fit max-w-[85%] sm:max-w-[min(70%,34rem)]",
              MIN_W_0,
              primaryFooter ? "group/msgcard pointer-events-none pb-4 -mb-4" : null,
            )}
            onPointerDown={primaryFooter ? revealForTouch : undefined}
          >
            <div
              data-testid="user-message-bubble"
              className={cn(
                "pointer-events-auto rounded-[20px] rounded-br-md px-4 py-2.5 text-[15px] leading-[24px]",
                "bg-secondary text-foreground/92 border border-border/60 shadow-2xs",
                "dark:bg-[#2c2a27] dark:text-[#e5e2dc] dark:border-white/[0.065]",
                MIN_W_0,
              )}
            >
              <ItemErrorBoundary resetKey={item.payload}>
                {quote ? <QuoteCard quote={quote} /> : null}
                <div data-quote-body={!item.partial && !streaming ? "" : undefined}><ItemView item={item} streaming={streaming} /></div>
              </ItemErrorBoundary>
            </div>
            {primaryFooter ? (
              <div
                data-testid="card-chrome"
                className={cn(CARD_FOOTER_CLS, touchRevealed && "pointer-events-auto opacity-100")}
              >
                {primaryFooter}
              </div>
            ) : null}
          </div>
        </div>
      </div>
    );
  }

  if (isAgentProse) {
    return (
      <div
        ref={rowRef}
        data-item-id={item.item_id}
        data-timeline-source={timelineSource}
        data-display-rank={displayRank}
        data-message-role="assistant"
        aria-live="off"
        className={cn("timeline-item", primaryFooter ? "group/msgcard" : null)}
        onPointerDown={primaryFooter ? revealForTouch : undefined}
      >
        <ItemErrorBoundary resetKey={item.payload}>
          <div
            data-testid="agent-message-prose"
            className={cn(
              "text-[15px] leading-[25px] text-foreground/92 dark:text-[#e2dfd9]",
              "[--stream-edge-color:color-mix(in_oklab,var(--foreground)_92%,transparent)] dark:[--stream-edge-color:#e2dfd9]",
              MIN_W_0,
            )}
          >
            <div data-quote-body={!item.partial && !streaming ? "" : undefined}><ItemView item={item} streaming={streaming} /></div>
          </div>
        </ItemErrorBoundary>
        {primaryFooter ? (
          <div
            data-testid="card-chrome"
            className={cn(CARD_FOOTER_CLS, touchRevealed && "pointer-events-auto opacity-100")}
          >
            {primaryFooter}
          </div>
        ) : null}
      </div>
    );
  }

  return (
    <div
      ref={rowRef}
      data-item-id={item.item_id}
      data-timeline-source={timelineSource}
      data-display-rank={displayRank}
      aria-live="off"
      className={cn(
        "timeline-item",
        secondaryFooter ? "group/msgcard" : null,
      )}
      onPointerDown={secondaryFooter ? revealForTouch : undefined}
    >
      <ItemErrorBoundary resetKey={item.payload}>
        <MessageCard config={config}>
          <CardHeader
            item={item}
            config={config}
            expanded={expanded}
            onToggle={handleToggle}
          />
          {showExpandedBody ? (
            <>
              <div
                data-quote-body={!config.ownQuoteBody && !item.partial && !streaming ? "" : undefined}
                className={cn("px-1 pt-0.5", secondaryFooter ? "pb-4" : "pb-1.5")}
              >
                <ItemView item={item} streaming={streaming} />
              </div>
              {secondaryFooter ? (
                <div
                  data-testid="card-chrome"
                  className={cn(CARD_FOOTER_CLS, touchRevealed && "pointer-events-auto opacity-100")}
                >
                  {secondaryFooter}
                </div>
              ) : null}
            </>
          ) : null}
        </MessageCard>
      </ItemErrorBoundary>
    </div>
  );
});
