"use client";

import type { InspectorActivitySection } from "@/lib/state/store";
import type { ReactNode } from "react";

import * as Popover from "@radix-ui/react-popover";
import { Eye, EyeOff, Mail } from "lucide-react";
import { useCallback } from "react";

import { AGENT_ROW_SELECTION_CLASS, AgentHoverDetails, AgentRowPill, AgentRowWorkingSlot, ATTENTION_BAR_CLASS, CurrentAgentHoverCard, useAgentRowHover } from "@/components/agents/agent-row";
import { activeLiveSubagents, RowActivity } from "@/components/agents/row-activity";
import { ContextMenu, ContextMenuContent, ContextMenuItem, ContextMenuTrigger } from "@/components/ui/context-menu";
import {
  isAgentWorking,
  liveConversationAddress,
  liveConversationLabel,
  type AgentUuid,
  type ConversationAddress,
  type LiveChatViewChange,
  type LiveConversationLink,
} from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { MIN_W_0 } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";
import { useLiveChatView } from "@/lib/transport/transport-context";
import { STATUS_MANUAL_UNREAD, STATUS_UNREAD, STATUS_WORKING, visibilityFailed } from "@/lib/shared-copy";

export interface LiveNode {
  readonly link: LiveConversationLink;
  readonly children: LiveNode[];
}

export function compareLiveAliases(a: { alias?: string | null }, b: { alias?: string | null }): number {
  if (a.alias == null) return b.alias == null ? 0 : 1;
  if (b.alias == null) return -1;
  return b.alias.length - a.alias.length || (a.alias === b.alias ? 0 : a.alias > b.alias ? -1 : 1);
}

export function visibleAgentTree(agents: readonly LiveConversationLink[], showHidden: boolean) {
  const byAgent = new Map(agents.map((link) => [link.agent, link]));
  const nodes = new Map<AgentUuid, LiveNode>();
  for (const link of agents.toSorted(compareLiveAliases)) {
    if (showHidden || !link.chat_view?.hidden) {
      nodes.set(link.agent, { link, children: [] });
    }
  }

  const roots: LiveNode[] = [];
  for (const node of nodes.values()) {
    let parent = node.link.parent?.agent;
    const seen = new Set([node.link.agent]);
    while (parent && !nodes.has(parent) && !seen.has(parent)) {
      seen.add(parent);
      parent = byAgent.get(parent)?.parent?.agent;
    }
    const parentNode = parent && !seen.has(parent) ? nodes.get(parent) : undefined;
    (parentNode?.children ?? roots).push(node);
  }
  return { nodes, roots };
}

interface TreeActions {
  active: ConversationAddress | null;
  onSelect: (address: ConversationAddress, agent: AgentUuid) => void;
  onInspectActivity?: (address: ConversationAddress, agent: AgentUuid, section: InspectorActivitySection) => void;
  hoverDetails?: ReactNode;
}

export function LiveAgentTree({ rows, ...actions }: TreeActions & {
  rows: readonly LiveNode[];
}) {
  const render = (node: LiveNode, depth: number) => (
    <LiveSidebarRow key={node.link.agent} node={node} depth={depth} renderChild={render} {...actions} />
  );
  return rows.map((node) => render(node, 0));
}

export function useSelectLiveRow() {
  const live = useLiveChatView();
  const updateView = live?.updateView;
  const beginReading = live?.beginReading;
  const showToast = useStore((s) => s.showToast);
  return useCallback((
    link: LiveConversationLink,
    onSelect: (address: ConversationAddress, agent: AgentUuid) => void,
  ) => {
    onSelect(liveConversationAddress(link), link.agent);
    if (typeof document === "undefined" || document.visibilityState !== "visible") return;
    const view = link.chat_view;
    if (view?.manual_unread_revision && link.capabilities?.clear_chat_unread) {
      beginReading?.(link.capabilities.advance_chat_seen ? link.agent : null);
      if (updateView) {
        void updateView(link.agent, {
          action: "clear_chat_unread",
          observed_revision: view.manual_unread_revision,
        }).catch(() => {
          showToast("Could not clear the unread mark");
        });
      }
    } else if (view?.unread && !view.manual_unread_revision && link.capabilities?.advance_chat_seen) {
      beginReading?.(link.agent);
    } else {
      beginReading?.(null);
    }
  }, [beginReading, showToast, updateView]);
}

function LiveSidebarRow({ node, depth, renderChild, active, onSelect, onInspectActivity, hoverDetails }: TreeActions & {
  node: LiveNode;
  depth: number;
  renderChild: (node: LiveNode, depth: number) => React.ReactNode;
}) {
  const updateView = useLiveChatView()?.updateView;
  const selectLiveRow = useSelectLiveRow();
  const showToast = useStore((s) => s.showToast);
  const link = node.link;
  const address = liveConversationAddress(link);
  const selected = active === address || active === link.agent;
  const label = liveConversationLabel(link);
  const { hoverOpen, onMouseEnter, onMouseLeave, dismissHover } = useAgentRowHover(link.agent, false);
  const view = link.chat_view;
  const working = isAgentWorking(link);
  const mayHide = view && link.capabilities?.set_chat_visibility;
  const mayMark = view && link.capabilities?.mark_chat_unread;
  const hasUnread = view?.unread ?? false;
  const unreadLabel = view?.manual_unread_revision ? STATUS_MANUAL_UNREAD : STATUS_UNREAD;
  async function change(change: LiveChatViewChange) {
    if (!updateView) return;
    try {
      await updateView(link.agent, change);
    } catch (error: unknown) {
      showToast(change.action === "set_chat_visibility"
        ? visibilityFailed(String(error))
        : change.action === "clear_chat_unread"
          ? "Could not clear the unread mark"
          : "Could not mark as unread");
    }
  }
  return (
    <li data-live-agent-alias={link.alias ?? undefined}>
      <Popover.Root open={hoverOpen}>
        <ContextMenu>
          <Popover.Anchor asChild>
            <ContextMenuTrigger asChild disabled={!updateView || (!mayHide && !mayMark)}>
              <div className="agent-row-item group relative">
                <AgentRowPill depth={depth} active={selected}>
                  <button
                    type="button"
                    aria-current={selected ? "true" : undefined}
                    onClick={() => {
                      dismissHover();
                      selectLiveRow(link, onSelect);
                    }}
                    onMouseEnter={onMouseEnter}
                    onMouseLeave={onMouseLeave}
                    className={cn(AGENT_ROW_SELECTION_CLASS, "relative before:absolute before:inset-x-0 before:-inset-y-1")}
                  >
                    <span className={cn("truncate", MIN_W_0, view?.hidden && "opacity-60")}>
                      {label}
                    </span>
                    {working ? <span className="sr-only">{STATUS_WORKING}</span> : null}
                  </button>
                  {onInspectActivity && (
                    <RowActivity agent={{
                      active_shells_count: link.active_shells_count ?? link.shells?.length,
                      active_schedules_count: link.active_schedules?.length,
                      active_workers_count: link.active_hidden_descendants_count ?? link.active_workers_count ?? (link.subagents ? activeLiveSubagents(link.subagents).length : undefined),
                    }} onInspect={(section) => {
                      dismissHover();
                      onInspectActivity(address, link.agent, section);
                    }} />
                  )}
                  <AgentRowWorkingSlot working={working} />
                  {hasUnread && (
                    <span
                      role="img"
                      aria-label={unreadLabel}
                      title={unreadLabel}
                      data-testid="attention-bar"
                      className={cn(ATTENTION_BAR_CLASS, "bg-meiva-sunset-orange")}
                    />
                  )}
                </AgentRowPill>
              </div>
            </ContextMenuTrigger>
          </Popover.Anchor>
          <ContextMenuContent>
            {mayMark && (
              <ContextMenuItem onSelect={() => void change({ action: "mark_chat_unread" })}>
                <Mail /> {"Mark as unread"}
              </ContextMenuItem>
            )}
            {mayHide && (
              <ContextMenuItem onSelect={() => void change({ action: "set_chat_visibility", hidden: !view.hidden })}>
                {view.hidden ? <Eye /> : <EyeOff />} {view.hidden ? "Unhide" : "Hide"}
              </ContextMenuItem>
            )}
          </ContextMenuContent>
        </ContextMenu>
        {hoverOpen && (
          <AgentHoverDetails value={hoverDetails}>
            <CurrentAgentHoverCard agent={link} displayLabel={label} />
          </AgentHoverDetails>
        )}
      </Popover.Root>
      {node.children.length > 0 && <ul>{node.children.map((child) => renderChild(child, depth + 1))}</ul>}
    </li>
  );
}
