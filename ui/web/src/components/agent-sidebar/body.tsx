"use client";

import { useTranslations } from "next-intl";
import { useMemo } from "react";

import { AgentHoverGroup, AgentRow as AgentRowItem } from "@/components/agents/agent-row";
import { SpawnPopover } from "./spawn-popover";
import { DirectoryControls, useSidebarDirectory } from "./directory";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Spinner } from "@/components/ui/spinner";
import { buildAgentTree, type AgentNode } from "@/lib/agents/agent-tree";
import type { AgentRow } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";

import type { InnerProps } from "./types";
import { FLEX, FLEX_1, MIN_H_0 } from "@/lib/layout/layout";

export function SidebarBody(props: InnerProps) {
  const t = useTranslations("sidebar");
  const { agents, ancestors, showAll, isLoading, pendingSpawnCount, onSpawn } = props;
  const directory = useSidebarDirectory("terminated", showAll && !isLoading);
  const pages = showAll ? directory.data?.pages : undefined;
  const tree = useMemo(() => {
    const cards = new Map<number, AgentRow>();
    for (const page of pages ?? []) {
      for (const agent of page.agents) cards.set(agent.agent_id, agent);
    }
    for (const agent of agents) cards.set(agent.agent_id, agent);
    const roster = [...cards.values()];
    if (showAll) return buildAgentTree(roster, { ancestors });
    return buildAgentTree(roster.filter((agent) => agent.display_to_user !== false), {
      hideTerminated: true,
      ancestors: [...(ancestors ?? []), ...roster],
    });
  }, [agents, ancestors, pages, showAll]);
  const treeProps = pendingSpawnCount > 0 ? { ...props, activeId: null } : props;

  return (
    <AgentHoverGroup>
      <ScrollArea className={cn(FLEX_1, MIN_H_0)}>
        {isLoading ? (
          <div className={cn("items-center justify-center py-8", FLEX)}>
            <Spinner label={t("loadingAgents")} />
          </div>
        ) : tree.length === 0 && pendingSpawnCount === 0 && (!showAll || directory.isSuccess) ? (
          // meiva:note
          // Zero agents is the one moment the create action needs words: a bare
          // + does not explain itself to someone who has never spawned (the
          // header keeps the icon for every other visit).
          // meiva:link ui/web/src/docs/frontend-components/frontend-components.md
          <div className="px-4 py-4 text-xs text-muted-foreground">
            <div className="space-y-2">
              <p>{t("emptyAgents")}</p>
              <SpawnPopover variant="cta" onSpawn={onSpawn} />
            </div>
          </div>
        ) : (
          <ul className="py-1">
            {Array.from({ length: pendingSpawnCount }, (_, i) => (
              <SpawningRow key={`spawning-${i}`} active={i === 0} />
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
        {showAll && !isLoading && <DirectoryControls directory={directory} />}
      </ScrollArea>
    </AgentHoverGroup>
  );
}

function SpawningRow({ active }: { active: boolean }) {
  return (
    <li className="agent-row-item relative" data-testid="spawning-row">
      <div
        className={cn(
          "agent-row-pill w-full text-left pr-2.5 font-mono text-xs leading-4 items-center gap-2",
          active
            ? "agent-row-pill-active bg-sidebar-accent text-sidebar-accent-foreground"
            : "text-muted-foreground",
          FLEX,
        )}
        style={{ paddingLeft: "10px" }}
      >
        <span className={cn("items-center min-h-4", FLEX_1, FLEX)}>
          <span className="text-[10px] opacity-60 leading-none">…</span>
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
  agent, depth, ancestorsIsLast, ...props
}: InnerProps & { agent: AgentRow; depth: number; ancestorsIsLast: readonly boolean[] }) {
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
