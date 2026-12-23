"use client";

import type { InspectorActivitySection } from "@/lib/state/store";
import type { ReactNode } from "react";

import * as Popover from "@radix-ui/react-popover";
import { ArrowRightLeft, CornerDownRight, CornerLeftUp, Eye, EyeOff, Mail, Pencil } from "lucide-react";
import { useCallback, useEffect, useRef, useState, type KeyboardEvent } from "react";

import { AGENT_ROW_SELECTION_CLASS, AgentHoverDetails, AgentRowPill, AgentRowWorkingSlot, ATTENTION_BAR_CLASS, CurrentAgentHoverCard, useAgentRowHover } from "@/components/agents/agent-row";
import { RowActivity } from "@/components/agents/row-activity";
import { MoveDialog } from "@/components/agent-sidebar/move-dialog";
import { NestDialog } from "@/components/agent-sidebar/nest-dialog";
import { ContextMenu, ContextMenuContent, ContextMenuItem, ContextMenuTrigger } from "@/components/ui/context-menu";
import { activeLiveSubagents, type LiveNode } from "@/lib/agents/live-tree";
import {
  isAgentWorking,
  isExternalAgent,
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
import { attentionStatus, hostNotAnswering, STATUS_WORKING, visibilityFailed } from "@/lib/shared-copy";

export { validateLabelDraft };

function focusAndSelect(input: HTMLInputElement | null) {
  if (!input) return;
  input.focus();
  input.select();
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
  // The dialog outlives the row: a moving Agent leaves this list and joins it again.
  const [moving, setMoving] = useState<LiveConversationLink | null>(null);
  const [nesting, setNesting] = useState<LiveConversationLink | null>(null);
  const live = useLiveChatView();
  const agents = live?.agents;
  const nest = live?.nest;
  const showToast = useStore((s) => s.showToast);
  const setNestedUnder = useCallback((agent: AgentUuid, under: AgentUuid | null) => {
    void nest?.(agent, under).catch((error: unknown) => {
      showToast(`Could not nest agent: ${String(error)}`);
    });
  }, [nest, showToast]);
  const render = (node: LiveNode, depth: number) => (
    <LiveSidebarRow key={node.link.agent} node={node} depth={depth} renderChild={render} onMove={setMoving} onNest={nest && setNesting} onUnnest={nest && setNestedUnder} {...actions} />
  );
  return (
    <>
      {rows.map((node) => render(node, 0))}
      {moving && <MoveDialog link={agents?.find((row) => row.agent === moving.agent) ?? moving} onClose={() => setMoving(null)} />}
      {nesting && <NestDialog link={nesting} agents={agents ?? []} onPick={(under) => setNestedUnder(nesting.agent, under)} onClose={() => setNesting(null)} />}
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

function LiveSidebarRow({ node, depth, renderChild, onMove, onNest, onUnnest, active, onSelect, onInspectActivity, hoverDetails }: TreeActions & {
  onMove: (link: LiveConversationLink) => void;
  onNest?: (link: LiveConversationLink) => void;
  onUnnest?: (agent: AgentUuid, under: null) => void;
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
  const unanswered = link.node !== undefined && live?.unavailableHosts?.includes(link.node) === true;
  const working = !unanswered && isAgentWorking(link);
  const rowState = unanswered ? hostNotAnswering(link.node) : working ? STATUS_WORKING : null;
  const mayRename = Boolean(setLabel);
  // A cloud client or an attached session is not the Host's to move.
  const mayMove = link.node !== undefined && !isExternalAgent(link);
  // Its Host records the nesting.
  const mayNest = link.node !== undefined && Boolean(onNest);
  const hasMenu = mayRename || mayMove || mayNest || (Boolean(updateView) && Boolean(view));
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
              <div className="agent-row-item group relative">
                <AgentRowPill depth={depth} active={selected} editing={editing}>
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
                    <button
                      type="button"
                      aria-current={selected ? "true" : undefined}
                      onClick={() => {
                        dismissHover();
                        selectLiveRow(link, onSelect);
                      }}
                      onDoubleClick={mayRename ? () => startRename(false) : undefined}
                      onMouseEnter={onMouseEnter}
                      onMouseLeave={onMouseLeave}
                      className={cn(AGENT_ROW_SELECTION_CLASS, "relative before:absolute before:inset-x-0 before:-inset-y-1")}
                    >
                      <span className={cn("truncate", MIN_W_0, (unanswered || view?.hidden) && "opacity-60")}>
                        {label}
                      </span>
                      {rowState ? <span className="sr-only">{rowState}</span> : null}
                    </button>
                  )}
                  {onInspectActivity && (
                    <RowActivity
                      agent={{
                        active_shells_count: link.active_shells_count ?? link.shells?.length,
                        active_schedules_count: link.active_schedules?.length,
                        active_workers_count: link.active_hidden_descendants_count ?? link.active_workers_count ?? (link.subagents ? activeLiveSubagents(link.subagents).length : undefined),
                      }}
                      schedules={link.active_schedules}
                      onInspect={(section) => {
                        dismissHover();
                        onInspectActivity(address, link.agent, section);
                      }}
                    />
                  )}
                  <AgentRowWorkingSlot working={working} unanswered={unanswered} />
                  {attention !== null && (
                    <span
                      role="img"
                      aria-label={attention}
                      title={attention}
                      data-testid="attention-bar"
                      className={cn(ATTENTION_BAR_CLASS, "bg-meiva-sunset-orange")}
                    />
                  )}
                </AgentRowPill>
              </div>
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
            {mayMove && (
              <ContextMenuItem onSelect={() => { dismissHover(); onMove(link); }}>
                <ArrowRightLeft /> {"Move to another Host…"}
              </ContextMenuItem>
            )}
          </ContextMenuContent>
        </ContextMenu>
        {hoverOpen && (
          <AgentHoverDetails value={hoverDetails}>
            <CurrentAgentHoverCard agent={unanswered ? { ...link, liveness: "unavailable" } : link} displayLabel={label} />
          </AgentHoverDetails>
        )}
      </Popover.Root>
      {node.children.length > 0 && <ul>{node.children.map((child) => renderChild(child, depth + 1))}</ul>}
    </li>
  );
}
