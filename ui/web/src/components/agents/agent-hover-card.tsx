"use client";

// meiva:note
// Cold entry waits 400ms so pointers sweeping across the tree never flash tooltips; once a card
// opens, moving to another row within 300ms skips the delay for sequential scanning, and leaving
// closes the pointer-events-none card immediately.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md

import * as Popover from "@radix-ui/react-popover";
import { CircleQuestionMark } from "lucide-react";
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

import { formatRelativeTime } from "@/lib/agents/sidebar";
import { modelLabel, reasoningEffortLabel } from "@/lib/contracts/models";
import { isExternalAgent, type AgentRow, type AgentStatus, type LiveAgentStatus, type LiveConversationLink } from "@/lib/contracts/types";
import { useWallDate } from "@/lib/format/now/use-wall-date";
import { cn } from "@/lib/format/utils";
import { harnessDisplayName, harnessLabel } from "@/lib/harness/harness";
import { useCoarsePointer } from "@/lib/input/use-coarse-pointer";
import { FLEX, MIN_W_0 } from "@/lib/layout/layout";
import { ATTENTION_LABEL_KEY } from "@/lib/agents/agent-attention";
import { useAgentAttention } from "@/lib/agents/use-agent-attention";
import { useFrozenChat } from "@/lib/transport/transport-context";

export const AGENT_HOVER_OPEN_DELAY_MS = 400;
export const AGENT_HOVER_WARMUP_MS = 300;

type AgentRowKey = Parameters<ReturnType<typeof useTranslations<"agentRow">>>[0];

const STATUS_LABEL_KEY: Record<AgentStatus, AgentRowKey> = {
  running: "statusWorking",
  idling: "statusIdling",
};

interface HoverWarmupCoordinator {
  isWarm: boolean;
  cooldownTimer: ReturnType<typeof setTimeout> | null;
  activeAgentId: number | string | null;
  closeActive: (() => void) | null;
}

const AgentHoverGroupContext =
  createContext<RefObject<HoverWarmupCoordinator> | null>(null);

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

function parseSpawnerAgentId(spawner: string): number | null {
  if (!spawner.startsWith("agent:")) return null;
  const parsed = Number(spawner.slice("agent:".length));
  return Number.isFinite(parsed) ? parsed : null;
}

// meiva:note
// The same mark the sidebar row shows for the same state: the question mark when a question
// awaits an answer, the orange dot otherwise. It deliberately does not follow the question
// priority colors, which put an Ask in blue and disagreed with the row.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
function AttentionMark({ question }: { question: boolean }) {
  return question ? (
    <CircleQuestionMark aria-hidden className="size-3 shrink-0 text-meiva-sunset-orange" />
  ) : (
    <span aria-hidden className="size-1.5 shrink-0 rounded-full bg-meiva-sunset-orange" />
  );
}

export function AgentHoverCard({
  agent,
  displayLabel,
}: {
  agent: AgentRow;
  displayLabel: string;
}) {
  const t = useTranslations("agentRow");
  const now = useWallDate();

  const attention = useAgentAttention(agent);
  const offline = agent.liveness_state === "offline";
  const launchFailed = agent.availability?.reason.startsWith("launch_") === true;
  const frozenChat = useFrozenChat();
  const activeTime = formatRelativeTime(agent.last_active_at, now);
  const spawnerAgentId = parseSpawnerAgentId(agent.spawner);
  // meiva:note
  // The model and reasoning effort the agent's calls run with, each on its own row: a hover
  // answers "what is this row doing" before the reader opens the inspector. Both arrive resolved
  // from the roster — the pin, else the model's own default, else the selection a subscription
  // harness settled at launch — so a name here is what the provider is asked for, not what
  // somebody typed. Both read through the shared presentation labels the inspector uses. A missing half renders nothing rather than a placeholder: the roster could
  // not resolve it (model catalog unavailable), and the card does not guess.
  // meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
  return (
    <AgentHoverContent>
        <p className="font-mono text-xs font-semibold leading-snug break-words">
          {displayLabel}
          {agent.display_to_user === false && (
            <span className="ml-2 rounded bg-sidebar-accent px-1 py-0.5 text-[10px] font-normal text-muted-foreground">{t("hidden")}</span>
          )}
        </p>

        <div className="mt-1.5 space-y-1 text-[11px]">
          <p className={cn("items-center gap-1.5 text-muted-foreground", MIN_W_0, FLEX)}>
            {!frozenChat && <>
              <span className="text-popover-foreground">
                {offline ? t("statusOffline") : t(STATUS_LABEL_KEY[agent.status])}
              </span>
              <span aria-hidden>·</span>
            </>}
            <span>{harnessLabel(agent.harness)}</span>
            <span aria-hidden>·</span>
            <span className="truncate font-mono">{agent.machine}</span>
          </p>

          {!frozenChat && <p className="tabular-nums text-muted-foreground">
            {t("hoverActive", { time: activeTime })}
          </p>}

          <AgentModelDetails model={agent.llm_model} effort={agent.reasoning_effort} />

          {agent.fork_source_agent_id != null ? (
            <p className="font-mono text-[10.5px] text-muted-foreground">
              {t("hoverForkedFrom", { id: agent.fork_source_agent_id })}
            </p>
          ) : spawnerAgentId != null ? (
            <p className="font-mono text-[10.5px] text-muted-foreground">
              {t("hoverCreatedBy", { id: spawnerAgentId })}
            </p>
          ) : null}

          {launchFailed ? (
            <p className="text-[10.5px] text-destructive">
              {t("launchFailed")}
            </p>
          ) : null}

          {attention !== null ? (
            <p className={cn("items-center gap-1.5 text-[10.5px]", FLEX)}>
              <AttentionMark question={attention === "question"} />
              <span>{t(ATTENTION_LABEL_KEY[attention])}</span>
            </p>
          ) : null}

        </div>
      </AgentHoverContent>
  );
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
  const now = useWallDate();
  const external = isExternalAgent(agent);
  const unreadCount = agent.unread_count ?? 0;
  const activeTime = agent.last_seen_at ? formatRelativeTime(agent.last_seen_at, now) : null;
  return (
    <AgentHoverContent>
      <p className={cn("items-center gap-1.5 font-mono text-xs font-semibold leading-snug break-words", FLEX)}>
        <span>{displayLabel}</span>
        {external && (
          <span className="shrink-0 rounded bg-sidebar-accent px-1 py-0.5 text-[10px] font-normal text-muted-foreground">
            {t("externalBadge")}
          </span>
        )}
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
        {unreadCount > 0 && (
          <p className={cn("items-center gap-1.5 text-[10.5px]", FLEX)}>
            <AttentionMark question={false} />
            <span>{t("unreadCount", { count: unreadCount })}</span>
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
