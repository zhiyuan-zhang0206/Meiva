"use client";

import { useTranslations } from "next-intl";
import { useMemo } from "react";

import { AgentHoverGroup, AgentRow as AgentRowItem } from "@/components/agents/agent-row";
import { SpawnPopover } from "./spawn-popover";
import { DirectoryControls } from "./directory";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Spinner } from "@/components/ui/spinner";
import { buildAgentTree, type AgentNode } from "@/lib/agents/agent-tree";
import { liveConversationAddress, type AgentRow, type LiveConversationLink } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { useStore } from "@/lib/state/store";

import type { InnerProps } from "./types";
import { FLEX, FLEX_1, MIN_H_0, MIN_W_0 } from "@/lib/layout/layout";

export function SidebarBody(props: InnerProps) {
  const t = useTranslations("sidebar");
  const openSettingsModal = useStore((s) => s.openSettingsModal);
  const { agents, ancestors, directory, showHidden, isLoading, pendingSpawnCount, onSpawn } = props;
  const tree = useMemo(() => {
    if (showHidden) return buildAgentTree(agents, { ancestors });
    return buildAgentTree(agents.filter((agent) => agent.display_to_user !== false), {
      ancestors: [...(ancestors ?? []), ...agents],
    });
  }, [agents, ancestors, showHidden]);
  const liveAgents = props.liveAgents ?? [];
  const treeProps = pendingSpawnCount > 0 ? { ...props, activeId: null } : props;

  return (
    <AgentHoverGroup>
      <ScrollArea className={cn(FLEX_1, MIN_H_0)}>
        {isLoading && liveAgents.length === 0 ? (
          <div className={cn("items-center justify-center py-8", FLEX)}>
            <Spinner label={t("loadingAgents")} />
          </div>
        ) : tree.length === 0 && liveAgents.length === 0 && pendingSpawnCount === 0 && (!showHidden || directory.isSuccess) ? (
          // meiva:note
          // Zero agents is the one moment the create action needs words: a bare
          // + does not explain itself to someone who has never spawned (the
          // header keeps the icon for every other visit).
          // meiva:link ui/web/src/docs/frontend-components/frontend-components.md
          <div className="px-4 py-4 text-xs text-muted-foreground">
            <div className="space-y-2">
              {showHidden ? <p>{t("emptyAgents")}</p> : (
                <p>
                  {t("emptyVisibleAgents")}{" "}
                  <button
                    type="button"
                    onClick={() => openSettingsModal({ anchor: "display-sidebar" })}
                    className="underline"
                  >
                    {t("hiddenAgentsSettings")}
                  </button>
                </p>
              )}
              <SpawnPopover variant="cta" onSpawn={onSpawn} />
            </div>
          </div>
        ) : (
          <ul className="py-1 px-1.5">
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
            {liveAgents.map((agent) => (
              <LiveSidebarRow
                key={agent.agent}
                agent={agent}
                active={treeProps.activeId === agent.agent || (treeProps.activeId !== null && String(treeProps.activeId) === agent.alias)}
                onSelect={() => props.onSelectLive?.(liveConversationAddress(agent))}
              />
            ))}
          </ul>
        )}
        {showHidden && !isLoading && <DirectoryControls directory={directory} />}
      </ScrollArea>
    </AgentHoverGroup>
  );
}

function LiveSidebarRow({ agent, active, onSelect }: {
  agent: LiveConversationLink;
  active: boolean;
  onSelect: () => void;
}) {
  return (
    <li className="agent-row-item group relative">
      <div
        className={cn(
          FLEX,
          "agent-row-pill w-full items-center pr-3 font-mono text-xs leading-4",
          active && "agent-row-pill-active bg-sidebar-accent text-sidebar-accent-foreground",
        )}
        style={{ paddingLeft: "10px" }}
      >
        <button
          type="button"
          aria-current={active ? "true" : undefined}
          onClick={onSelect}
          className={cn(MIN_W_0, "min-h-5 w-full cursor-default truncate text-left pointer-coarse:min-h-6")}
        >
          {agent.label ?? (agent.alias ? `#${agent.alias}` : agent.agent)}
        </button>
      </div>
    </li>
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
        <span className={cn("items-center min-h-5 pointer-coarse:min-h-6", FLEX_1, FLEX)}>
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
  const { agent_id: id, agent_uuid: uuid } = agent;
  const { onMarkUnread } = props;
  return (
    <AgentRowItem
      agent={agent}
      label={agent.label ?? undefined}
      active={props.activeId === id}
      pending={props.pendingActions[id]}
      depth={depth}
      ancestorsIsLast={ancestorsIsLast}
      onSelect={() => props.onSelect(agent)}
      onMarkUnread={onMarkUnread && uuid ? () => onMarkUnread(uuid, id) : undefined}
      onInspect={props.onInspect && ((section) => props.onInspect?.(id, section))}
      onVisibility={props.onVisibility && ((visible) => props.onVisibility?.(id, visible))}
      onRestart={(msg) => props.onRestart(id, msg)}
      onFork={(prompt) => props.onFork(id, prompt)}
      onCompact={() => props.onCompact(id)}
      onRename={(label) => props.onRename(id, label)}
    />
  );
}
