"use client";

import { unshownDescendantCount } from "@/lib/agents/descendants";
import type { ActivitySection } from "@/lib/state/store";
import type { ReactNode } from "react";

import * as Popover from "@radix-ui/react-popover";
import { CornerDownRight, CornerLeftUp, Eye, EyeOff, GitFork, Mail, Pencil } from "lucide-react";
import { useCallback, useEffect, useRef, useState, type KeyboardEvent } from "react";

import { AGENT_ROW_SELECTION_CLASS, AgentHoverDetails, AgentRow, AgentRowName, AttentionMark, CurrentAgentHoverCard, useAgentRowHover } from "@/components/agents/agent-row";
import { RowActivity } from "@/components/agents/row-activity";
import { ForkDialog } from "@/components/agent-sidebar/fork-dialog";
import { NestDialog } from "@/components/agent-sidebar/nest-dialog";
import { ContextMenu, ContextMenuContent, ContextMenuItem, ContextMenuTrigger } from "@/components/ui/context-menu";
import { type LiveNode } from "@/lib/agents/live-tree";
import {
  isAgentUuid,
  isAgentWorking,
  liveConversationAddress,
  liveConversationLabel,
  MAX_LABEL_LENGTH,
  validateLabelDraft,
  type AgentUuid,
  type ConversationAddress,
  type LiveChatViewChange,
  type LiveConversationLink,
} from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";
import { useLiveChatView } from "@/lib/transport/transport-context";
import { attentionStatus, STATUS_WORKING, visibilityFailed } from "@/lib/shared-copy";

export { validateLabelDraft };

function focusAndSelect(input: HTMLInputElement | null) {
  if (!input) return;
  input.focus();
  input.select();
}

interface TreeActions {
  active: ConversationAddress | null;
  onSelect: (address: ConversationAddress, agent: AgentUuid) => void;
  onInspectActivity?: (address: ConversationAddress, agent: AgentUuid, section: ActivitySection) => void;
  hoverDetails?: ReactNode;
}

export function LiveAgentTree({ rows, ...actions }: TreeActions & {
  rows: readonly LiveNode[];
}) {
  const [nesting, setNesting] = useState<LiveConversationLink | null>(null);
  const [forking, setForking] = useState<LiveConversationLink | null>(null);
  const live = useLiveChatView();
  const agents = live?.agents;
  const nest = live?.nest;
  const fork = live?.fork;
  const showToast = useStore((s) => s.showToast);
  const setNestedUnder = useCallback((agent: AgentUuid, under: AgentUuid | null) => {
    void nest?.(agent, under).catch((error: unknown) => {
      showToast(`Could not nest agent: ${String(error)}`);
    });
  }, [nest, showToast]);
  const submitFork = useCallback(async (source: AgentUuid, options: { label: string; prompt?: string }) => {
    if (!fork) return;
    const created = await fork(source, options);
    if (created.status === "scheduled") {
      showToast("Fork scheduled for the end of the current turn");
      return;
    }
    if (!isAgentUuid(created.agent)) {
      throw new Error("Invalid forked agent identifier");
    }
    const createdUuid = created.agent;
    const address = liveConversationAddress({ agent: createdUuid, alias: created.alias });
    actions.onSelect(address, createdUuid);
  }, [actions, fork, showToast]);
  const render = (node: LiveNode, depth: number) => (
    <LiveSidebarRow
      key={node.link.agent}
      node={node}
      depth={depth}
      renderChild={render}
      onNest={nest && setNesting}
      onUnnest={nest && setNestedUnder}
      onFork={fork && setForking}
      agents={agents}
      {...actions}
    />
  );
  return (
    <>
      {rows.map((node) => render(node, 0))}
      {nesting && <NestDialog link={nesting} agents={agents ?? []} onPick={(under) => setNestedUnder(nesting.agent, under)} onClose={() => setNesting(null)} />}
      {forking && <ForkDialog link={forking} working={isAgentWorking(forking)} onSubmit={(options) => submitFork(forking.agent, options)} onClose={() => setForking(null)} />}
    </>
  );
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
    if (view?.manual_unread_revision) {
      beginReading?.(link.agent);
      if (updateView) {
        void updateView(link.agent, {
          action: "clear_chat_unread",
          observed_revision: view.manual_unread_revision,
        }).catch(() => {
          showToast("Could not clear the unread mark");
        });
      }
    } else if (view?.unread) {
      beginReading?.(link.agent);
    } else {
      beginReading?.(null);
    }
  }, [beginReading, showToast, updateView]);
}

function LiveSidebarRow({ node, depth, renderChild, onNest, onUnnest, onFork, agents, active, onSelect, onInspectActivity, hoverDetails }: TreeActions & {
  onNest?: (link: LiveConversationLink) => void;
  onUnnest?: (agent: AgentUuid, under: null) => void;
  onFork?: (link: LiveConversationLink) => void;
  agents?: readonly LiveConversationLink[];
  node: LiveNode;
  depth: number;
  renderChild: (node: LiveNode, depth: number) => React.ReactNode;
}) {
  const live = useLiveChatView();
  const updateView = live?.updateView;
  const setLabel = live?.setLabel;
  const selectLiveRow = useSelectLiveRow();
  const showToast = useStore((s) => s.showToast);
  const link = node.link;
  const address = liveConversationAddress(link);
  const selected = active === address || active === link.agent;
  const label = liveConversationLabel(link);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const renameInputRef = useRef<HTMLInputElement | null>(null);
  const renameDoneRef = useRef(false);
  const pendingRenameFocusRef = useRef(false);
  const focusOnMountRef = useRef(false);
  const focusFrameRef = useRef<number | null>(null);
  const { hoverOpen, onMouseEnter, onMouseLeave, dismissHover } = useAgentRowHover(link.agent, editing);
  const view = link.chat_view;
  const working = isAgentWorking(link);
  const rowState = working ? STATUS_WORKING : null;
  const mayRename = Boolean(setLabel);
  // Its Host records the nesting.
  const mayNest = link.node !== undefined && Boolean(onNest);
  const mayFork = link.node !== undefined && Boolean(onFork);
  const hasMenu = mayRename || mayNest || mayFork || (Boolean(updateView) && Boolean(view));
  const forkSource = link.fork_source_agent;
  const forkSourceLabel = forkSource
    ? (() => {
        const match = agents?.find((candidate) => candidate.agent === forkSource);
        return match ? liveConversationLabel(match) : forkSource.slice(0, 8);
      })()
    : undefined;
  const attention = attentionStatus(view);

  useEffect(() => {
    if (!editing) {
      if (focusFrameRef.current !== null) {
        cancelAnimationFrame(focusFrameRef.current);
        focusFrameRef.current = null;
      }
      return;
    }
    if (focusOnMountRef.current) {
      focusOnMountRef.current = false;
      focusAndSelect(renameInputRef.current);
    }
  }, [editing]);

  useEffect(() => () => {
    if (focusFrameRef.current !== null) cancelAnimationFrame(focusFrameRef.current);
  }, []);

  function startRename(fromContextMenu: boolean) {
    if (!setLabel) return;
    dismissHover();
    renameDoneRef.current = false;
    pendingRenameFocusRef.current = fromContextMenu;
    focusOnMountRef.current = !fromContextMenu;
    setDraft(link.label ?? "");
    setEditing(true);
  }

  function cancelRename() {
    if (renameDoneRef.current) return;
    renameDoneRef.current = true;
    setEditing(false);
  }

  function finishRename(source: "enter" | "blur") {
    if (renameDoneRef.current) return;
    const checked = validateLabelDraft(draft);
    if (!checked.ok) {
      showToast(checked.error);
      if (source === "blur") {
        renameDoneRef.current = true;
        setEditing(false);
      }
      return;
    }
    renameDoneRef.current = true;
    setEditing(false);
    if (checked.value === (link.label ?? "") || !setLabel) return;
    void setLabel(link.agent, checked.value).catch((error: unknown) => {
      showToast(`Could not rename agent: ${String(error)}`);
    });
  }

  function onRenameKeyDown(e: KeyboardEvent<HTMLInputElement>) {
    if (e.nativeEvent.isComposing || e.key === "Process") return;
    if (e.key === "Enter") {
      e.preventDefault();
      e.stopPropagation();
      finishRename("enter");
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      cancelRename();
    }
  }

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
            <ContextMenuTrigger asChild disabled={!hasMenu || editing}>
              <AgentRow
                depth={depth}
                active={selected}
                editing={editing}
                working={working}
                attentionBar={attention !== null ? (
                  <AttentionMark question={view?.has_open_question === true} label={attention} />
                ) : null}
                activity={
                  <RowActivity
                    agent={{
                      active_shells_count: link.active_shells_count ?? link.shells?.length,
                      active_schedules_count: link.active_schedules_count ?? link.active_schedules?.length,
                      active_descendants_count: unshownDescendantCount(link.descendants),
                    }}
                    onInspect={onInspectActivity && ((section) => {
                      dismissHover();
                      onInspectActivity(address, link.agent, section);
                    })}
                  />
                }
              >
                {editing ? (
                  <div
                    className={cn(
                      AGENT_ROW_SELECTION_CLASS,
                      "gap-0 relative",
                      view?.hidden && "opacity-60",
                    )}
                  >
                    {link.alias != null && (
                      <span className="shrink-0 whitespace-pre">{`#${link.alias} · `}</span>
                    )}
                    <input
                      ref={renameInputRef}
                      type="text"
                      aria-label="Rename agent"
                      autoComplete="off"
                      autoCorrect="off"
                      autoCapitalize="none"
                      spellCheck={false}
                      enterKeyHint="done"
                      data-form-type="other"
                      data-1p-ignore=""
                      data-lpignore="true"
                      maxLength={MAX_LABEL_LENGTH}
                      value={draft}
                      placeholder={link.alias != null ? "Label" : link.agent}
                      onChange={(e) => setDraft(e.target.value)}
                      onKeyDown={onRenameKeyDown}
                      onBlur={() => finishRename("blur")}
                      className={cn(
                        "w-full h-4 appearance-none bg-transparent border-0 p-0 m-0 outline-none ring-0 focus:outline-none focus:ring-0 focus-visible:outline-none [font:inherit] [line-height:inherit] [color:inherit] placeholder:text-muted-foreground/50 selection:bg-primary/20",
                        MIN_W_0,
                        FLEX_1,
                      )}
                    />
                    {rowState ? <span className="sr-only">{rowState}</span> : null}
                  </div>
                ) : (
                  <AgentRowName
                    aria-current={selected ? "true" : undefined}
                    onClick={() => {
                      dismissHover();
                      selectLiveRow(link, onSelect);
                    }}
                    onDoubleClick={mayRename ? () => startRename(false) : undefined}
                    onMouseEnter={onMouseEnter}
                    onMouseLeave={onMouseLeave}
                    dimmed={view?.hidden}
                    state={rowState}
                  >
                    {label}
                  </AgentRowName>
                )}
              </AgentRow>
            </ContextMenuTrigger>
          </Popover.Anchor>
          <ContextMenuContent
            onCloseAutoFocus={(e) => {
              if (!pendingRenameFocusRef.current) return;
              pendingRenameFocusRef.current = false;
              e.preventDefault();
              focusFrameRef.current = requestAnimationFrame(() => {
                focusFrameRef.current = null;
                focusAndSelect(renameInputRef.current);
              });
            }}
          >
            {mayRename && (
              <ContextMenuItem onSelect={() => startRename(true)}>
                <Pencil /> {"Rename"}
              </ContextMenuItem>
            )}
            {mayFork && (
              <ContextMenuItem
                title={working ? "Schedule a fork for the end of the current turn" : undefined}
                onSelect={() => { dismissHover(); onFork?.(link); }}
              >
                <GitFork /> {working ? "Fork (at turn end)" : "Fork"}
              </ContextMenuItem>
            )}
            {updateView && view && (
              <ContextMenuItem onSelect={() => void change({ action: "mark_chat_unread" })}>
                <Mail /> {"Mark as unread"}
              </ContextMenuItem>
            )}
            {updateView && view && (
              <ContextMenuItem onSelect={() => void change({ action: "set_chat_visibility", hidden: !view.hidden })}>
                {view.hidden ? <Eye /> : <EyeOff />} {view.hidden ? "Unhide" : "Hide"}
              </ContextMenuItem>
            )}
            {mayNest && (
              <ContextMenuItem onSelect={() => { dismissHover(); onNest?.(link); }}>
                <CornerDownRight /> {"Nest under…"}
              </ContextMenuItem>
            )}
            {mayNest && link.nested_under && (
              <ContextMenuItem onSelect={() => onUnnest?.(link.agent, null)}>
                <CornerLeftUp /> {"Unnest"}
              </ContextMenuItem>
            )}
          </ContextMenuContent>
        </ContextMenu>
        {hoverOpen && (
          <AgentHoverDetails value={hoverDetails}>
            <CurrentAgentHoverCard agent={link} displayLabel={label} forkSourceLabel={forkSourceLabel} />
          </AgentHoverDetails>
        )}
      </Popover.Root>
      {node.children.length > 0 && <ul>{node.children.map((child) => renderChild(child, depth + 1))}</ul>}
    </li>
  );
}
