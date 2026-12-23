"use client";

import * as Popover from "@radix-ui/react-popover";
import { useMemo } from "react";

import { AgentHoverContent, AgentHoverGroup, useAgentRowHover } from "@/components/agents/agent-row";
import { DescendantTree } from "@/components/agents/descendant-tree";
import { AGENT_ACTIVITIES } from "@/components/agents/row-activity";
import { Section } from "@/components/inspector/inspector-section";
import { descendantName, descendantTree, ownedBy, type DescendantNode } from "@/lib/agents/descendants";
import { isAgentUuid, liveConversationAddress, type AgentUuid, type LiveDescendant, type LiveShell } from "@/lib/contracts/types";
import { useNow } from "@/lib/format/now/use-now";
import { formatUptime } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { harnessDisplayName } from "@/lib/harness/harness";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import { useStore, type InspectorActivitySection } from "@/lib/state/store";
import { useLiveChatView, useWallNow } from "@/lib/transport/transport-context";
import { SOURCE_HARNESS, harnessSessionScope } from "@/lib/shared-copy";

/** The tree below the Agent that the Inspector shows. */
export function useDescendants(listed: readonly LiveDescendant[] | undefined): DescendantNode[] {
  const liveChat = useLiveChatView();
  const activeId = useStore((state) => state.activeId);
  const continuation = liveChat?.continuation;
  const roster = liveChat?.agents;
  const selectedAgent = isAgentUuid(activeId) ? activeId :
    continuation?.address === activeId ? continuation.agent :
      roster?.find((agent) => liveConversationAddress(agent) === activeId)?.agent;
  return useMemo(
    () => descendantTree(selectedAgent, roster ?? [], listed),
    [selectedAgent, roster, listed],
  );
}

export function DescendantsSection({ descendants, total, onInspectActivity }: {
  descendants: readonly DescendantNode[];
  total: number;
  onInspectActivity?: (agent: AgentUuid, section: InspectorActivitySection) => void;
}) {
  if (total === 0 && descendants.length === 0) return null;
  const { Icon, section, title } = AGENT_ACTIVITIES.descendants;
  function select(agent: AgentUuid) {
    const { setActiveId, setMobileSidebarOpen } = useStore.getState();
    setActiveId(agent);
    setMobileSidebarOpen(false);
  }

  return (
    <Section icon={<Icon className="size-3" aria-hidden />} title={title} focusTarget={section} badge={String(total)}>
      {/* Outdented so the rows' names and right column sit on the section's edges. */}
      <div className="-mx-2.5">
        <DescendantTree
          nodes={descendants}
          total={total}
          onSelect={select}
          onInspect={(agent, target) => {
            select(agent);
            onInspectActivity?.(agent, target);
          }}
        />
      </div>
    </Section>
  );
}

export function ShellsSection({ shells = [], descendants = [] }: {
  shells?: readonly LiveShell[];
  descendants?: readonly DescendantNode[];
}) {
  const below = ownedBy(descendants, (node) => node.shells);
  const count = below.reduce((sum, group) => sum + group.items.length, shells.length);
  if (count === 0) return null;
  const { Icon, section, title } = AGENT_ACTIVITIES.shells;
  const list = (owned: readonly LiveShell[]) => (
    <ul className="space-y-1">
      {owned.map((task) => <BackgroundTaskRow key={task.task_id} task={task} />)}
    </ul>
  );
  return (
    <Section icon={<Icon className="size-3" aria-hidden />} title={title} focusTarget={section} badge={String(count)}>
      <AgentHoverGroup>
        {shells.length > 0 && list(shells)}
        {below.map(({ owner, items }) => (
          <div key={owner.key} role="group" aria-label={descendantName(owner)}>
            <p className="truncate pt-1.5 pb-0.5 text-[10.5px] text-muted-foreground">{descendantName(owner)}</p>
            {list(items)}
          </div>
        ))}
      </AgentHoverGroup>
    </Section>
  );
}

function BackgroundTaskRow({ task }: { task: LiveShell }) {
  const now = useNow(1_000, useWallNow());
  const openedAt = task.started_at ? Date.parse(task.started_at) : NaN;
  const duration = Number.isFinite(openedAt)
    ? Math.max(0, Math.floor((now.getTime() - openedAt) / 1000))
    : task.uptime_seconds;
  const isHarness = task.source === "harness";
  const kind = "Shell";
  const shellSessionId = isHarness ? null : (task.shell_session_id ?? null);
  const harnessName = task.harness ? harnessDisplayName(task.harness) : SOURCE_HARNESS;
  const subtitle = isHarness
    ? `${kind} · ${harnessName}`
    : `${kind}${shellSessionId != null ? ` · #${shellSessionId}` : ""}`;
  const label = task.label ?? "(unnamed)";
  const { hoverOpen, onMouseEnter, onMouseLeave } = useAgentRowHover(task.task_id, false);
  return (
    <li className="rounded-md border border-border bg-sidebar-accent/40">
      <Popover.Root open={hoverOpen}>
        <Popover.Anchor asChild>
          <div
            className={cn(FLEX, MIN_W_0, "w-full cursor-default items-center gap-2 rounded px-2.5 py-1.5 text-left")}
            onMouseEnter={onMouseEnter}
            onMouseLeave={onMouseLeave}
          >
            <span className={cn(MIN_W_0, FLEX_1)}>
              <span className="block truncate text-xs font-medium">
                {label}
              </span>
              <span className="block truncate text-[10.5px] text-muted-foreground">
                {subtitle}
              </span>
            </span>
            {duration != null && (
              <span className="shrink-0 font-mono text-[10.5px] tabular-nums text-muted-foreground">
                {formatUptime(duration)}
              </span>
            )}
          </div>
        </Popover.Anchor>
        {hoverOpen && (
          <AgentHoverContent testId="shell-hover-card" className="w-72 max-w-[calc(100vw-1rem)]">
            <p className="font-mono text-xs font-medium leading-snug break-words">
              {label}
            </p>
            <p className="mt-1.5 text-[10.5px] text-muted-foreground">
              {isHarness ? harnessSessionScope(harnessName) : subtitle}
              {duration != null && (
                <>
                  {" · "}
                  <span className="font-mono tabular-nums">{formatUptime(duration)}</span>
                </>
              )}
            </p>
          </AgentHoverContent>
        )}
      </Popover.Root>
    </li>
  );
}
