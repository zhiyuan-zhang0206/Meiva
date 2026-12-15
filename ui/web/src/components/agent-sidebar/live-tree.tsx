"use client";

import type { InspectorActivitySection } from "@/lib/state/store";

import * as Popover from "@radix-ui/react-popover";
import { Eye, EyeOff, Mail } from "lucide-react";
import { useTranslations } from "next-intl";
import { useMemo, useState } from "react";

import { AGENT_ROW_SELECTION_CLASS, AgentRowPill, CurrentAgentHoverCard, useAgentRowHover } from "@/components/agents/agent-row";
import { RowActivity } from "@/components/agents/row-activity";
import { ContextMenu, ContextMenuContent, ContextMenuItem, ContextMenuTrigger } from "@/components/ui/context-menu";
import { useSyncedShimmer } from "@/components/ui/use-synced-shimmer";
import {
  isExternalAgent,
  liveConversationAddress,
  liveConversationLabel,
  type AgentUuid,
  type ConversationAddress,
  type LiveChatViewChange,
  type LiveConversationLink,
} from "@/lib/contracts/types";
import { harnessDisplayName } from "@/lib/harness/harness";
import { cn } from "@/lib/format/utils";
import { MIN_W_0 } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";
import { useLiveChatView } from "@/lib/transport/transport-context";

interface LiveNode {
  readonly key: string;
  readonly alias?: string | null;
  readonly label?: string | null;
  readonly link?: LiveConversationLink;
  readonly children: LiveNode[];
}

export function compareLiveAliases(a: { alias?: string | null }, b: { alias?: string | null }): number {
  if (a.alias == null) return b.alias == null ? 0 : 1;
  if (b.alias == null) return -1;
  return b.alias.length - a.alias.length || (a.alias === b.alias ? 0 : a.alias > b.alias ? -1 : 1);
}

function visibleTree(agents: readonly LiveConversationLink[]): LiveNode[] {
  const nodes = new Map<string, LiveNode>();
  const byAlias = new Map<string, LiveNode[]>();
  const addAlias = (alias: string | null | undefined, node: LiveNode) => {
    if (alias == null) return;
    const list = byAlias.get(alias);
    if (list) list.push(node);
    else byAlias.set(alias, [node]);
  };
  for (const link of agents) {
    const node: LiveNode = { key: link.agent, alias: link.alias, link, children: [] };
    nodes.set(node.key, node);
    addAlias(link.alias, node);
  }
  for (const link of agents) {
    for (const ancestor of link.ancestors ?? []) {
      if (byAlias.has(ancestor.alias)) continue;
      const node: LiveNode = { key: `ancestor:${ancestor.alias}`, ...ancestor, children: [] };
      nodes.set(node.key, node);
      addAlias(ancestor.alias, node);
    }
  }
  const uniqueNode = (alias: string | null | undefined): LiveNode | undefined => {
    if (alias == null) return undefined;
    const matches = byAlias.get(alias);
    return matches?.length === 1 ? matches[0] : undefined;
  };
  const parents = new Map<string, string>();
  for (const link of agents) {
    const parentNode = uniqueNode(link.parent_alias) ??
      link.ancestors?.map((ancestor) => uniqueNode(ancestor.alias)).find((node) => node !== undefined);
    if (parentNode && parentNode.key !== link.agent) {
      parents.set(link.agent, parentNode.key);
    }
  }
  for (const link of agents) {
    for (const [position, ancestor] of (link.ancestors ?? []).entries()) {
      const ancestorKey = `ancestor:${ancestor.alias}`;
      const ancestorNode = nodes.get(ancestorKey);
      if (!ancestorNode || parents.has(ancestorKey)) continue;
      const parent = link.ancestors?.slice(position + 1)
        .map((entry) => uniqueNode(entry.alias))
        .find((node) => node !== undefined);
      if (parent && parent.key !== ancestorKey) {
        parents.set(ancestorKey, parent.key);
      }
    }
  }
  const roots: LiveNode[] = [];
  for (const node of [...nodes.values()].sort(compareLiveAliases)) {
    const parent = parents.get(node.key);
    const visited = new Set([node.key]);
    let cursor = parent;
    while (cursor !== undefined && !visited.has(cursor) && visited.size <= 32) {
      visited.add(cursor);
      cursor = parents.get(cursor);
    }
    const parentNode = cursor === undefined && parent !== undefined ? nodes.get(parent) : undefined;
    (parentNode?.children ?? roots).push(node);
  }
  return roots;
}

interface TreeActions {
  active: ConversationAddress | null;
  onSelect: (address: ConversationAddress) => void;
  onInspectActivity?: (address: ConversationAddress, agent: AgentUuid, section: InspectorActivitySection) => void;
}

function withoutHidden(rows: readonly LiveNode[]): LiveNode[] {
  return rows.flatMap((row) => {
    const children = withoutHidden(row.children);
    return row.link?.chat_view?.hidden ? children : [{ ...row, children }];
  }).sort(compareLiveAliases);
}

export function LiveAgentTree({ agents, showHidden, ...actions }: TreeActions & {
  agents: readonly LiveConversationLink[];
  showHidden: boolean;
}) {
  const tree = useMemo(() => {
    const rows = visibleTree(agents);
    return showHidden ? rows : withoutHidden(rows);
  }, [agents, showHidden]);
  const render = (node: LiveNode, depth: number) => (
    <LiveSidebarRow key={node.key} node={node} depth={depth} renderChild={render} {...actions} />
  );
  return tree.map((node) => render(node, 0));
}

function LiveSidebarRow({ node, depth, renderChild, active, onSelect, onInspectActivity }: TreeActions & {
  node: LiveNode;
  depth: number;
  renderChild: (node: LiveNode, depth: number) => React.ReactNode;
}) {
  const t = useTranslations("agentRow");
  const updateView = useLiveChatView()?.updateView;
  const showToast = useStore((s) => s.showToast);
  const [updating, setUpdating] = useState(false);
  const link = node.link;
  const address = link === undefined ? null : liveConversationAddress(link);
  const selected = link !== undefined && (active === address || active === link.agent);
  const label = link ? liveConversationLabel(link) : node.label ? `#${node.alias} · ${node.label}` : `#${node.alias}`;
  const { hoverOpen, onMouseEnter, onMouseLeave, dismissHover } = useAgentRowHover(node.key, !link);
  const view = link?.chat_view;
  const external = link ? isExternalAgent(link) : false;
  const unreadCount = link?.unread_count ?? 0;
  const working = link?.status === "running";
  const titleRef = useSyncedShimmer(working);
  const mayHide = view && link.capabilities?.set_chat_visibility;
  const mayMark = view && link.capabilities?.mark_chat_unread;
  const hasUnread = (view?.unread ?? false) || unreadCount > 0;
  const unreadLabel = view?.manual_unread_revision
    ? t("statusManualUnread")
    : unreadCount > 0
      ? t("unreadCount", { count: unreadCount })
      : t("statusUnread");
  const externalTitle = link?.harness
    ? t("externalAgentLabel", { harness: harnessDisplayName(link.harness) })
    : t("externalBadge");
  async function change(change: LiveChatViewChange) {
    if (!link || !updateView) return;
    setUpdating(true);
    try {
      await updateView(link.agent, change);
    } catch (error: unknown) {
      showToast(change.action === "set_chat_visibility"
        ? t("visibilityFailed", { error: String(error) }) : t("markUnreadFailed"));
    } finally {
      setUpdating(false);
    }
  }
  return (
    <li data-live-agent-alias={node.alias ?? undefined}>
      <Popover.Root open={hoverOpen}>
        <ContextMenu>
          <Popover.Anchor asChild>
            <ContextMenuTrigger asChild disabled={!updateView || (!mayHide && !mayMark)}>
              <div className="agent-row-item group relative">
                <AgentRowPill depth={depth} active={selected}>
                  {address === null ? <span className={AGENT_ROW_SELECTION_CLASS}>{label}</span> : (
                    <button
                      type="button"
                      aria-current={selected ? "true" : undefined}
                      onClick={() => {
                        dismissHover();
                        onSelect(address);
                      }}
                      onMouseEnter={onMouseEnter}
                      onMouseLeave={onMouseLeave}
                      className={cn(AGENT_ROW_SELECTION_CLASS, "relative before:absolute before:inset-x-0 before:-inset-y-1")}
                    >
                      <span
                        ref={titleRef}
                        className={cn("truncate", MIN_W_0, working && "agent-title-working", view?.hidden && "opacity-60")}
                      >
                        {label}
                      </span>
                      {working ? <span className="sr-only">{t("statusWorking")}</span> : null}
                    </button>
                  )}
                  {external && (
                    <span
                      data-testid="external-agent-badge"
                      title={externalTitle}
                      className="ml-1 shrink-0 rounded bg-sidebar-accent px-1 py-0.5 text-[9.5px] font-medium leading-none text-muted-foreground"
                    >
                      {t("externalBadge")}
                    </span>
                  )}
                  {unreadCount > 0 && (
                    <span
                      data-testid="unread-count-badge"
                      aria-label={t("unreadCount", { count: unreadCount })}
                      className="ml-1 shrink-0 rounded-full bg-meiva-sunset-orange px-1.5 py-0.5 text-[9.5px] font-semibold tabular-nums leading-none text-white"
                    >
                      {unreadCount > 99 ? "99+" : unreadCount}
                    </span>
                  )}
                  {link && address !== null && onInspectActivity && (
                    <RowActivity agent={{
                      active_schedules_count: link.active_schedules?.length,
                      active_workers_count: link.active_workers_count,
                    }} onInspect={(section) => {
                      dismissHover();
                      onInspectActivity(address, link.agent, section);
                    }} />
                  )}
                  {hasUnread && (
                    <span
                      role="img"
                      aria-label={unreadLabel}
                      title={unreadLabel}
                      data-testid="attention-bar"
                      className="pointer-events-none absolute right-[10px] top-1/2 h-3.5 w-[2.5px] -translate-y-1/2 rounded-full bg-meiva-sunset-orange"
                    />
                  )}
                </AgentRowPill>
              </div>
            </ContextMenuTrigger>
          </Popover.Anchor>
          <ContextMenuContent>
            {mayMark && (
              <ContextMenuItem onSelect={() => void change({ action: "mark_chat_unread" })} disabled={updating}>
                <Mail /> {t("menuMarkUnread")}
              </ContextMenuItem>
            )}
            {mayHide && (
              <ContextMenuItem onSelect={() => void change({ action: "set_chat_visibility", hidden: !view.hidden })} disabled={updating}>
                {view.hidden ? <Eye /> : <EyeOff />} {view.hidden ? t("unhide") : t("hide")}
              </ContextMenuItem>
            )}
          </ContextMenuContent>
        </ContextMenu>
        {hoverOpen && link && <CurrentAgentHoverCard agent={link} displayLabel={label} />}
      </Popover.Root>
      {node.children.length > 0 && <ul>{node.children.map((child) => renderChild(child, depth + 1))}</ul>}
    </li>
  );
}
