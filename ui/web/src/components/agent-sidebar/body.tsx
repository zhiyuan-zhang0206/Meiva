"use client";

import { ChevronRight } from "lucide-react";
import { useTranslations } from "next-intl";
import { useId, useMemo, useState } from "react";

import { AgentHoverGroup, AgentRow as AgentRowItem } from "@/components/agents/agent-row";
import { SpawnPopover } from "./spawn-popover";
import { AgentArchive } from "./archive";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Spinner } from "@/components/ui/spinner";
import { buildAgentTree, type AgentNode } from "@/lib/agents/agent-tree";
import { useSidebarSort, type FlatSortKey, type SidebarSort } from "@/lib/agents/sidebar";
import { useStore } from "@/lib/state/store";
import type { AgentRow } from "@/lib/contracts/types";
import { useUserSettings } from "@/lib/state/use-user-settings";
import { cn } from "@/lib/format/utils";

import type { InnerProps } from "./types";
import { FLEX, FLEX_1, MIN_H_0 } from "@/lib/layout/layout";

// ── Expanded sidebar body ──

// Ascending comparator per sort key; direction is applied by sortAgentsFlat.
function compareAsc(a: AgentRow, b: AgentRow, key: FlatSortKey): number {
  switch (key) {
    case "id":
      return a.agent_id - b.agent_id;
    case "last_active": {
      const ta = a.last_active_at ? new Date(a.last_active_at).getTime() : 0;
      const tb = b.last_active_at ? new Date(b.last_active_at).getTime() : 0;
      return ta - tb;
    }
    case "status":
      return a.status.localeCompare(b.status);
  }
}

// Sort agents for flat list mode (key + direction).
function sortAgentsFlat(agents: AgentRow[], sort: SidebarSort): AgentRow[] {
  const sign = sort.dir === "asc" ? 1 : -1;
  return [...agents].sort((a, b) => sign * compareAsc(a, b, sort.key));
}


export function SidebarBody(props: InnerProps) {
  const t = useTranslations("sidebar");
  const {
    agents,
    pendingSpawnCount,
    showTerminated,
    viewMode,
    onSpawn,
    isLoading,
  } = props;

  // searchQuery (store) drives the list filter below; the search INPUT itself
  // lives in the floating SearchOverlay (#723), not inline in the sidebar.
  const searchQuery = useStore((s) => s.searchQuery);
  const { sort } = useSidebarSort();
  // meiva:note
  // Quiet defaults (RCS): opt-in (`=== true`, default off).
  // meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
  const { settings: userSettings } = useUserSettings();
  const showAgentStatus = userSettings["display.show_agent_status"] === true;


  const [hiddenOpen, setHiddenOpen] = useState(false);
  const hiddenId = useId();
  const { visibleAgents, hiddenAgents } = useMemo(() => {
    const visibleAgents: AgentRow[] = [];
    const hiddenAgents: AgentRow[] = [];
    for (const agent of agents) {
      (agent.display_to_user === false ? hiddenAgents : visibleAgents).push(agent);
    }
    return { visibleAgents, hiddenAgents };
  }, [agents]);

  const isEmpty = agents.length === 0 && pendingSpawnCount === 0;
  const hasPending = pendingSpawnCount > 0;

  const rosterPending = isLoading;

  const treeProps: InnerProps = hasPending
    ? { ...props, activeId: null }
    : props;

  // Compute flat sorted list (only used in flat mode).
  const flatAgents = useMemo(
    () => sortAgentsFlat(visibleAgents, sort),
    [visibleAgents, sort],
  );

  // The coherent roster carries links without loading historical cards.
  const tree = useMemo(
    () => buildAgentTree(visibleAgents, sort, { ancestors: [...(props.ancestors ?? []), ...hiddenAgents] }),
    [visibleAgents, hiddenAgents, sort, props.ancestors],
  );


  return (
    <AgentHoverGroup>
      {/* ── Agent list ── */}
      <ScrollArea className={cn(FLEX_1, MIN_H_0)}>
        {rosterPending ? (
          <div className={cn("items-center justify-center py-8", FLEX)}>
            <Spinner label={t("loadingAgents")} />
          </div>
        ) : isEmpty ? (
          // meiva:note
          // Zero agents is the one moment the create action needs words: a bare
          // + does not explain itself to someone who has never spawned (the
          // header keeps the icon for every other visit).
          // meiva:link ui/web/src/docs/frontend-components/frontend-components.md
          <div className="px-4 py-4 text-xs text-muted-foreground">
            {searchQuery ? t("noResults") : null}
            {!searchQuery && (
              <div className="space-y-2">
                <p>{t("emptyAgents")}</p>
                <SpawnPopover variant="cta" onSpawn={onSpawn} />
              </div>
            )}
          </div>
        ) : viewMode === "flat" ? (
          <ul className="py-1">
            {Array.from({ length: pendingSpawnCount }, (_, i) => (
              <SpawningRow key={`spawning-${i}`} active={i === 0} showStatus={showAgentStatus} />
            ))}
            {flatAgents.map((agent) => (
              <SidebarAgentRow key={agent.agent_id} agent={agent} {...treeProps} />
            ))}
          </ul>
        ) : (
          <ul className="py-1">
            {Array.from({ length: pendingSpawnCount }, (_, i) => (
              <SpawningRow key={`spawning-${i}`} active={i === 0} showStatus={showAgentStatus} />
            ))}
            {tree.map((node) => (
              <TreeNode
                key={node.agent.agent_id}
                node={node}
                depth={0}
                ancestorsIsLast={[]}
                {...treeProps}
              />
            ))}
          </ul>
        )}
        {showTerminated && <AgentArchive props={treeProps} />}
        {hiddenAgents.length > 0 && (
          <div className="px-0 py-1">
            <button
              type="button"
              aria-expanded={hiddenOpen}
              aria-controls={hiddenOpen ? hiddenId : undefined}
              className={cn(FLEX, "mx-1.5 w-[calc(100%-0.75rem)] items-center gap-1.5 rounded-md px-2.5 py-1.5 text-left text-xs text-muted-foreground hover:bg-sidebar-accent hover:text-foreground")}
              onClick={() => setHiddenOpen(!hiddenOpen)}
            >
              <ChevronRight aria-hidden className={cn("size-3", hiddenOpen && "rotate-90")} />
              {t("hiddenAgents", { count: hiddenAgents.length })}
            </button>
            {hiddenOpen && (
              <ul id={hiddenId}>
                {sortAgentsFlat(hiddenAgents, sort).map((agent) => (
                  <SidebarAgentRow key={agent.agent_id} agent={agent} {...treeProps} />
                ))}
              </ul>
            )}
          </div>
        )}
      </ScrollArea>
    </AgentHoverGroup>
  );
}

// Placeholder row for an in-flight spawn. The row itself is direct feedback to
// a user-initiated click, but its *motion* (pulse dot + spinner) counts as a
// dynamic signal and follows the status-color opt-in: quiet mode renders a
// neutral static placeholder instead.
function SpawningRow({ active, showStatus }: { active: boolean; showStatus: boolean }) {
  return (
    <li className="agent-row-item relative" data-testid="spawning-row">
      <div
        className={cn(
          "agent-row-pill w-full text-left pr-2.5 font-mono text-xs leading-4 items-center gap-2",
          active
            ? "agent-row-pill-active bg-sidebar-accent text-sidebar-accent-foreground"
            : "text-muted-foreground",
            FLEX
        )}
        style={{ paddingLeft: "10px" }}
      >
        {/* status dot follows the same opt-in as agent rows: hidden entirely
            when display.show_agent_status is off. */}
        {showStatus ? (
          <span className="size-1.5 rounded-full shrink-0 bg-slate-400 animate-pulse" />
        ) : null}
        <span className={cn("items-center min-h-4", FLEX_1, FLEX)}>
          {showStatus ? (
            <Spinner className="size-3 opacity-60" />
          ) : (
            <span className="text-[10px] opacity-60 leading-none">…</span>
          )}
        </span>
        <span className="w-9 shrink-0" />
      </div>
    </li>
  );
}

interface TreeNodeProps extends InnerProps {
  node: AgentNode;
  depth: number;
  ancestorsIsLast: readonly boolean[];
}

function TreeNode({ node, depth, ancestorsIsLast, ...rest }: TreeNodeProps) {
  const childAncestors = [...ancestorsIsLast, node.isLast];
  return (
    <>
      <SidebarAgentRow agent={node.agent} depth={depth} ancestorsIsLast={childAncestors} {...rest} />
      {node.children.map((child) => (
        <TreeNode
          key={child.agent.agent_id}
          node={child}
          depth={depth + 1}
          ancestorsIsLast={childAncestors}
          {...rest}
        />
      ))}
    </>
  );
}

function SidebarAgentRow({
  agent, depth = 0, ancestorsIsLast = [], ...props
}: InnerProps & { agent: AgentRow; depth?: number; ancestorsIsLast?: readonly boolean[] }) {
  const id = agent.agent_id;
  return (
    <AgentRowItem
      agent={agent}
      label={agent.label ?? undefined}
      active={props.activeId === id}
      pending={props.pendingActions[id]}
      depth={depth}
      ancestorsIsLast={ancestorsIsLast}
      onSelect={() => props.onSelect(id)}
      onInspect={props.onInspect && ((section) => props.onInspect?.(id, section))}
      onVisibility={props.onVisibility && ((visible) => props.onVisibility?.(id, visible))}
      onTerminate={() => props.onTerminate(id)}
      onForceKill={() => props.onTerminate(id, true)}
      onRestart={(msg) => props.onRestart(id, msg)}
      onResurrect={(prompt) => props.onResurrect(id, prompt)}
      onFork={(prompt) => props.onFork(id, prompt)}
      onCompact={() => props.onCompact(id)}
      onRename={(label) => props.onRename(id, label)}
    />
  );
}
