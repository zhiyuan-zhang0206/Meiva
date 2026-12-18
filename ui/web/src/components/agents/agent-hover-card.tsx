"use client";

// meiva:note
// Cold entry waits 400ms so pointers sweeping across the tree never flash tooltips; once a card
// opens, moving to another row within 300ms skips the delay for sequential scanning, and leaving
// closes the pointer-events-none card immediately.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md

import * as Popover from "@radix-ui/react-popover";
import { useTranslations } from "next-intl";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from "react";

import { modelLabel, reasoningEffortLabel } from "@/lib/contracts/models";
import type { LiveAgentStatus, LiveConversationLink } from "@/lib/contracts/types";
import { useWallDate } from "@/lib/format/now/use-wall-date";
import { formatRelative } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { harnessDisplayName } from "@/lib/harness/harness";
import { useCoarsePointer } from "@/lib/input/use-coarse-pointer";
import { FLEX, MIN_W_0 } from "@/lib/layout/layout";

const AGENT_HOVER_OPEN_DELAY_MS = 400;
const AGENT_HOVER_WARMUP_MS = 300;

type AgentRowKey = Parameters<ReturnType<typeof useTranslations<"agentRow">>>[0];

interface HoverWarmupCoordinator {
  isWarm: boolean;
  cooldownTimer: ReturnType<typeof setTimeout> | null;
  activeAgentId: number | string | null;
  closeActive: (() => void) | null;
}

const AgentHoverGroupContext =
  createContext<RefObject<HoverWarmupCoordinator> | null>(null);

const AgentHoverDetailsContext = createContext<ReactNode>(null);
export const AgentHoverDetails = AgentHoverDetailsContext.Provider;

export function AgentHoverGroup({ children }: { children: ReactNode }) {
  const coordinatorRef = useRef<HoverWarmupCoordinator>({
    isWarm: false,
    cooldownTimer: null,
    activeAgentId: null,
    closeActive: null,
  });

  useEffect(() => {
    const coord = coordinatorRef.current;
    return () => {
      if (coord.cooldownTimer != null) {
        clearTimeout(coord.cooldownTimer);
        coord.cooldownTimer = null;
      }
    };
  }, []);

  return (
    <AgentHoverGroupContext.Provider value={coordinatorRef}>
      {children}
    </AgentHoverGroupContext.Provider>
  );
}

export interface AgentRowHoverHandlers {
  hoverOpen: boolean;
  onMouseEnter: () => void;
  onMouseLeave: () => void;
  dismissHover: () => void;
}

export function useAgentRowHover(
  agentId: number | string,
  disabled: boolean,
): AgentRowHoverHandlers {
  const coarsePointer = useCoarsePointer();
  const hoverDisabled = disabled || coarsePointer;
  const groupCoordinatorRef = useContext(AgentHoverGroupContext);
  const localCoordinatorRef = useRef<HoverWarmupCoordinator>({
    isWarm: false,
    cooldownTimer: null,
    activeAgentId: null,
    closeActive: null,
  });
  const coordinatorRef = groupCoordinatorRef ?? localCoordinatorRef;

  const [hoverOpen, setHoverOpen] = useState(false);
  const openTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const clearOpenTimer = useCallback(() => {
    if (openTimerRef.current != null) {
      clearTimeout(openTimerRef.current);
      openTimerRef.current = null;
    }
  }, []);

  const activateRow = () => {
    const coordinator = coordinatorRef.current;
    if (coordinator.activeAgentId !== null && coordinator.activeAgentId !== agentId) {
      coordinator.closeActive?.();
    }
    coordinator.isWarm = true;
    coordinator.activeAgentId = agentId;
    coordinator.closeActive = () => setHoverOpen(false);
    setHoverOpen(true);
  };

  const onMouseEnter = () => {
    if (hoverDisabled) return;
    clearOpenTimer();
    const coordinator = coordinatorRef.current;
    if (coordinator.cooldownTimer != null) {
      clearTimeout(coordinator.cooldownTimer);
      coordinator.cooldownTimer = null;
    }
    if (coordinator.isWarm) {
      activateRow();
      return;
    }
    openTimerRef.current = setTimeout(() => {
      openTimerRef.current = null;
      activateRow();
    }, AGENT_HOVER_OPEN_DELAY_MS);
  };

  const onMouseLeave = () => {
    clearOpenTimer();
    const coordinator = coordinatorRef.current;
    const wasActive = hoverOpen || coordinator.activeAgentId === agentId;
    if (wasActive) {
      setHoverOpen(false);
      if (coordinator.activeAgentId === agentId) {
        coordinator.activeAgentId = null;
        coordinator.closeActive = null;
      }
      if (coordinator.cooldownTimer != null) {
        clearTimeout(coordinator.cooldownTimer);
      }
      coordinator.cooldownTimer = setTimeout(() => {
        coordinator.cooldownTimer = null;
        coordinator.isWarm = false;
      }, AGENT_HOVER_WARMUP_MS);
    }
  };

  const dismissHover = () => {
    clearOpenTimer();
    setHoverOpen(false);
    const coordinator = coordinatorRef.current;
    if (coordinator.activeAgentId === agentId) {
      coordinator.activeAgentId = null;
      coordinator.closeActive = null;
    }
    if (coordinator.cooldownTimer != null) {
      clearTimeout(coordinator.cooldownTimer);
      coordinator.cooldownTimer = null;
    }
    coordinator.isWarm = false;
  };

  useEffect(() => {
    const coordinator = coordinatorRef.current;
    return () => {
      clearOpenTimer();
      if (coordinator.activeAgentId === agentId) {
        coordinator.activeAgentId = null;
        coordinator.closeActive = null;
      }
    };
  }, [agentId, clearOpenTimer, coordinatorRef]);

  return {
    hoverOpen: hoverOpen && !hoverDisabled,
    onMouseEnter,
    onMouseLeave,
    dismissHover,
  };
}

function UnreadMark() {
  return <span aria-hidden className="size-1.5 shrink-0 rounded-full bg-meiva-sunset-orange" />;
}

function AgentHoverContent({ children }: { children: ReactNode }) {
  return (
    <Popover.Portal>
      <Popover.Content
        role="tooltip"
        data-testid="agent-hover-card"
        side="right"
        align="start"
        sideOffset={8}
        collisionPadding={8}
        onOpenAutoFocus={(e) => e.preventDefault()}
        onCloseAutoFocus={(e) => e.preventDefault()}
        className="pointer-events-none z-50 w-60 rounded-lg border border-border bg-popover/95 p-2.5 text-popover-foreground shadow-xl backdrop-blur outline-none"
      >
        {children}
      </Popover.Content>
    </Popover.Portal>
  );
}

const LIVE_STATUS_LABEL_KEY: Record<LiveAgentStatus, AgentRowKey> = {
  online: "statusOnline",
  running: "statusWorking",
  idling: "statusIdling",
};

export function CurrentAgentHoverCard({ agent, displayLabel }: { agent: LiveConversationLink; displayLabel: string }) {
  const t = useTranslations("agentRow");
  const details = useContext(AgentHoverDetailsContext);
  const now = useWallDate();
  const activeTime = agent.last_seen_at ? formatRelative(agent.last_seen_at, now) : null;
  return (
    <AgentHoverContent>
      <p className="font-mono text-xs font-semibold leading-snug break-words">
        {displayLabel}
      </p>
      <div className="mt-1.5 space-y-1 text-[11px]">
        {(agent.status != null || Boolean(agent.harness && agent.node)) && (
          <p className={cn("items-center gap-1.5 text-muted-foreground", MIN_W_0, FLEX)}>
            {agent.status && (
              <>
                <span className="text-popover-foreground">{t(LIVE_STATUS_LABEL_KEY[agent.status])}</span>
                {Boolean(agent.harness ?? agent.node) && <span aria-hidden>·</span>}
              </>
            )}
            {agent.harness && <span>{harnessDisplayName(agent.harness)}</span>}
            {agent.harness && agent.node && <span aria-hidden>·</span>}
            {agent.node && <span className="truncate font-mono">{agent.node}</span>}
          </p>
        )}
        {agent.client_name && agent.client_name !== agent.label && (
          <p className="truncate font-mono text-[10.5px] text-muted-foreground">{agent.client_name}</p>
        )}
        {activeTime && (
          <p className="tabular-nums text-muted-foreground">{t("hoverActive", { time: activeTime })}</p>
        )}
        <AgentModelDetails model={agent.llm_model} effort={agent.reasoning_effort} />
        {details}
        {agent.chat_view?.unread && (
          <p className={cn("items-center gap-1.5 text-[10.5px]", FLEX)}>
            <UnreadMark />
            <span>
              {agent.chat_view.manual_unread_revision !== null
                ? t("statusManualUnread")
                : t("statusUnread")}
            </span>
          </p>
        )}
      </div>
    </AgentHoverContent>
  );
}


function AgentModelDetails({ model, effort }: { model?: string | null; effort?: string | null }) {
  const t = useTranslations("agentRow");
  return (
    <>
      {model != null && (
        <p className={cn("items-center gap-1.5 text-[10.5px] text-muted-foreground", FLEX)} data-testid="agent-hover-model">
          <span className="shrink-0">{t("hoverModel")}</span>
          <span className="truncate text-popover-foreground">{modelLabel(model)}</span>
        </p>
      )}
      {effort != null && (
        <p className={cn("items-center gap-1.5 text-[10.5px] text-muted-foreground", FLEX)} data-testid="agent-hover-effort">
          <span className="shrink-0">{t("hoverEffort")}</span>
          <span className="truncate text-popover-foreground">{reasoningEffortLabel(effort)}</span>
        </p>
      )}
    </>
  );
}
