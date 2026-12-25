"use client";

// meiva:note
// Cold entry waits 400ms so pointers sweeping across the tree never flash tooltips; once a card
// opens, moving to another row within 300ms skips the delay for sequential scanning, and leaving
// closes the pointer-events-none card immediately.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md

import * as Popover from "@radix-ui/react-popover";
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
import { agentLivenessState, type AgentLivenessState, type LiveConversationLink } from "@/lib/contracts/types";
import { useWallDate } from "@/lib/format/now/use-wall-date";
import { formatRelative } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { harnessDisplayName } from "@/lib/harness/harness";
import { useCoarsePointer } from "@/lib/input/use-coarse-pointer";
import { FLEX, MIN_W_0 } from "@/lib/layout/layout";
import { attentionStatus } from "@/lib/shared-copy";

const AGENT_HOVER_OPEN_DELAY_MS = 400;
const AGENT_HOVER_WARMUP_MS = 300;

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

export function AgentHoverContent({
  children,
  className,
  testId = "agent-hover-card",
}: {
  children: ReactNode;
  className?: string;
  testId?: string;
}) {
  return (
    <Popover.Portal>
      <Popover.Content
        role="tooltip"
        data-testid={testId}
        side="right"
        align="start"
        sideOffset={8}
        collisionPadding={8}
        onOpenAutoFocus={(e) => e.preventDefault()}
        onCloseAutoFocus={(e) => e.preventDefault()}
        className={cn(
          "pointer-events-none z-50 w-60 rounded-lg border border-border bg-popover/95 p-2.5 text-popover-foreground shadow-xl backdrop-blur outline-none",
          className,
        )}
      >
        {children}
      </Popover.Content>
    </Popover.Portal>
  );
}

export const LIVE_LIVENESS_LABELS: Record<AgentLivenessState, string> = {
  working: "Working",
  active: "Active",
  idle: "Idle",
  unavailable: "Unavailable",
};

export function CurrentAgentHoverCard({ agent, displayLabel, forkSourceLabel }: {
  agent: LiveConversationLink;
  displayLabel: string;
  forkSourceLabel?: string;
}) {
  const details = useContext(AgentHoverDetailsContext);
  const now = useWallDate();
  const activeTime = agent.last_active_at ? formatRelative(agent.last_active_at, now) : null;
  const liveness = agentLivenessState(agent);
  const attention = attentionStatus(agent.chat_view);
  const livenessText = liveness && (liveness === "unavailable" && agent.last_seen_at
    ? `Last contact ${formatRelative(agent.last_seen_at, now)}`
    : LIVE_LIVENESS_LABELS[liveness]);
  const forkText = forkSourceLabel ?? agent.fork_source_agent?.slice(0, 8);
  return (
    <AgentHoverContent>
      <p className="font-mono text-xs font-semibold leading-snug break-words">
        {displayLabel}
      </p>
      <div className="mt-1.5 space-y-1 text-[11px]">
        {(liveness != null || Boolean(agent.harness && agent.node)) && (
          <p className={cn("flex-wrap items-center gap-x-1.5 text-muted-foreground", MIN_W_0, FLEX)}>
            {livenessText && (
              <>
                <span className="whitespace-nowrap text-popover-foreground">{livenessText}</span>
                {Boolean(agent.harness ?? agent.node) && <span aria-hidden>·</span>}
              </>
            )}
            {agent.harness && <span className="whitespace-nowrap">{harnessDisplayName(agent.harness)}</span>}
            {agent.harness && agent.node && <span aria-hidden>·</span>}
            {agent.node && <span className="truncate font-mono">{agent.node}</span>}
          </p>
        )}
        {forkText && (
          <p className="truncate text-muted-foreground" data-testid="agent-hover-fork-source">
            {`Forked from ${forkText}`}
          </p>
        )}
        {activeTime && (
          <p className="tabular-nums text-muted-foreground">{`Active ${activeTime}`}</p>
        )}
        <AgentModelDetails model={agent.llm_model} effort={agent.reasoning_effort} />
        {details}
        {attention !== null && (
          <p className={cn("items-center gap-1.5 text-[10.5px]", FLEX)}>
            <UnreadMark />
            <span>{attention}</span>
          </p>
        )}
      </div>
    </AgentHoverContent>
  );
}


export function AgentModelDetails({ model, effort }: { model?: string | null; effort?: string | null }) {
  const hasModel = model != null && model.length > 0;
  const hasEffort = effort != null && effort.length > 0;
  if (!hasModel && !hasEffort) return null;
  return (
    <p className={cn("items-center gap-1.5 text-[10.5px] text-muted-foreground", MIN_W_0, FLEX)}>
      {hasModel && (
        <span className="truncate text-popover-foreground" data-testid="agent-hover-model">
          {modelLabel(model)}
        </span>
      )}
      {hasModel && hasEffort && <span aria-hidden>·</span>}
      {hasEffort && (
        <span className="shrink-0 text-popover-foreground" data-testid="agent-hover-effort">
          {reasoningEffortLabel(effort)}
        </span>
      )}
    </p>
  );
}
