// meiva:note
// Tree-guide: a 1px vertical line per depth level (absolutely positioned,
// full row height), drawn only for ancestors that are not the last child —
// visually equivalent to the GitHub file tree. No ├/└ glyphs; hierarchy
// is expressed through indent + vertical lines, cleaner than ASCII.
// Default grey, no active / hover highlight swap (we tried path-stem
// highlighting, but it stole focus visually; the active row's background highlight is
// already distinctive enough).

import { isImeComposition } from "@/lib/input/enter-to-send";

import * as Popover from "@radix-ui/react-popover";
import { Eye, EyeOff, GitFork, Mail, Pencil, RotateCw, Shrink } from "lucide-react";
import dynamic from "next/dynamic";
import { useTranslations } from "next-intl";

import { useRef, useState } from "react";

import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuSeparator,
  ContextMenuTrigger,
} from "@/components/ui/context-menu";
import { ATTENTION_LABEL_KEY } from "@/lib/agents/agent-attention";
import { useAgentAttention } from "@/lib/agents/use-agent-attention";
import type { AgentRow } from "@/lib/contracts/types";
import type { InspectorActivitySection } from "@/lib/state/store";
import { isAgentRunning, type PendingAction } from "@/lib/agents/use-agents";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, FLEX_COL, MIN_W_0 } from "@/lib/layout/layout";
import {
  AGENT_HOVER_OPEN_DELAY_MS,
  AGENT_HOVER_WARMUP_MS,
  AgentHoverCard,
  AgentHoverGroup,
  CurrentAgentHoverCard,
  useAgentRowHover,
} from "./agent-hover-card";
import { WorkingRing } from "@/components/ui/working-ring";
import { RowActivity } from "./row-activity";
import { RowActions } from "./row-actions";

export {
  AGENT_HOVER_OPEN_DELAY_MS,
  AGENT_HOVER_WARMUP_MS,
  AgentHoverGroup,
  CurrentAgentHoverCard,
  useAgentRowHover,
};

// Radix Dialog is needed only after an advanced prompt-taking menu action;
// closed rows keep no modal payload in the initial graph.
const LazyPromptDialog = dynamic(() =>
  import("@/components/agents/agent-prompt-dialog").then((module) => module.PromptDialog),
  { loading: () => null },
);

export interface AgentRowProps {
  agent: AgentRow;
  label: string | undefined; // undefined → default `#N`
  active: boolean;
  pending: PendingAction | undefined;
  /** Tree depth (top level = 0); drives left-side indent. */
  depth: number;
  /** Whether each ancestor on the chain is its parent's last child —
   *  ordered root → direct parent. index 0 = furthest ancestor (root),
   *  index depth-1 = direct parent. d-th ancestor isLast → don't draw a
   *  vertical line at that depth (the family branch has ended). */
  ancestorsIsLast: readonly boolean[];
  onSelect: () => void;
  onMarkUnread?: () => Promise<void>;
  onInspect?: (section: InspectorActivitySection) => void;
  onVisibility?: (show: boolean) => void;
  onRestart: (message: string) => void;
  /** Fork a child agent from this agent's latest checkpoint. An optional
   *  prompt seeds the child's first turn (the "with prompt..." menu item);
   *  omit it for a plain fork. */
  onFork: (prompt?: string) => void;
  onRename: (label: string) => void;
  onCompact: () => void;
}

/** Per-level indent (px). 14 = 1px guide line + surrounding spacing. */
const INDENT = 14;
const MAX_VISIBLE_DEPTH = 4;
// meiva:note
// The guide aligns with the center of its ancestor's left marker when visible
// (16px row padding plus 3px marker radius).
const BAR_X_BASE = 19;

/** 1px vertical line per depth level spanning the full row height.
 *  Drawn for every ancestor depth — every child at every level gets a
 *  vertical bar so the lineage column is contiguous from top to bottom.
 *  In dark mode /20 alpha is too faint on the sidebar bg to be visible;
 *  bump to /40 so it stands out from the row. */
function TreeGuides({ depth }: { depth: number }) {
  if (depth === 0) return null;
  const bars: React.ReactNode[] = [];
  for (let d = 0; d < depth; d++) {
    bars.push(
      <span
        key={d}
        aria-hidden
        data-testid="tree-guide"
        data-depth={d}
        style={{ left: BAR_X_BASE + d * INDENT }}
        className="z-10 pointer-events-none absolute inset-y-0 w-px bg-muted-foreground/20 dark:bg-muted-foreground/40"
      />,
    );
  }
  return <>{bars}</>;
}


export const AGENT_ROW_SELECTION_CLASS = cn(
  FLEX, MIN_W_0, FLEX_1,
  "cursor-default select-none items-center gap-2 text-left min-h-5 pointer-coarse:min-h-6 [-webkit-touch-callout:none]",
);

// meiva:note
// Every sidebar row ends in a reserved 12px slot whether or not the agent is working, and the
// working ring lights inside it. Its 12px leading margin is the lane of the attention bar
// (`ATTENTION_BAR_CLASS`), so the row's right edge reads: activity icons, attention bar, ring.
// Starting or stopping work moves nothing: titles, activity icons and the bar keep their place,
// and the rings of all working rows share one column.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
export function AgentRowWorkingSlot({ working }: { working: boolean }) {
  return (
    <span aria-hidden data-testid="working-slot" className="ml-3 grid size-3 shrink-0 place-items-center text-muted-foreground">
      {working ? <WorkingRing className="size-3" /> : null}
    </span>
  );
}

/** The attention bar, centered in the 12px lane between the activity icons and the working slot
 *  (offsets count from the row item, whose 6px padding sits outside the pill). */
export const ATTENTION_BAR_CLASS =
  "pointer-events-none absolute right-[29px] top-1/2 -translate-y-1/2 h-3.5 w-[2.5px] rounded-full";

export function AgentRowPill({ depth, active, children }: { depth: number; active: boolean; children: React.ReactNode }) {
  const visibleDepth = Math.min(depth, MAX_VISIBLE_DEPTH);
  return (
    <>
      <TreeGuides depth={visibleDepth} />
      <div
        className={cn(
          FLEX, "agent-row-pill w-full items-center pr-1.5 font-mono text-xs leading-4",
          active && "agent-row-pill-active bg-sidebar-accent text-sidebar-accent-foreground",
        )}
        style={{ paddingLeft: `min(${10 + visibleDepth * INDENT}px, 30%)` }}
      >
        {children}
      </div>
    </>
  );
}

export function AgentRow({
  agent,
  label,
  active,
  pending,
  depth,
  onSelect,
  onMarkUnread,
  onInspect,
  onVisibility,
  onRestart,
  onFork,
  onRename,
  onCompact,
}: AgentRowProps) {
  const t = useTranslations("agentRow");
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const renameInputRef = useRef<HTMLInputElement | null>(null);
  const pendingRenameRef = useRef(false);
  const focusRenameOnCloseRef = useRef(false);
  const [forkOpen, setForkOpen] = useState(false);
  const [markingUnread, setMarkingUnread] = useState(false);

  const offline = agent.liveness_state === "offline";
  const working = isAgentRunning(agent);
  // meiva:note
  // Runner reachability takes precedence over attention on the existing bar.
  // Attention keeps its own read and question state while the runner is offline.
  // meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
  const attention = useAgentAttention(agent);
  const barLabel = offline ? t("statusOffline") : attention === null ? null : t(ATTENTION_LABEL_KEY[attention]);

  // #ID and label coexist, complementing each other: `#180 · screen-permission` or `#180` (when there's no label)
  const displayLabel = label ? `#${agent.agent_id} · ${label}` : `#${agent.agent_id}`;

  const submit = () => {
    onRename(draft);
    setEditing(false);
  };

  const markUnread = async () => {
    if (!onMarkUnread || markingUnread) return;
    setMarkingUnread(true);
    try {
      await onMarkUnread();
    } finally {
      setMarkingUnread(false);
    }
  };

  const restart = () => {
    onRestart(t("restartMessage"));
  };

  const { hoverOpen, onMouseEnter, onMouseLeave, dismissHover } = useAgentRowHover(
    agent.agent_id,
    editing,
  );

  const startRename = () => {
    dismissHover();
    setDraft(label ?? "");
    setEditing(true);
  };

  const visible = agent.display_to_user !== false;
  const visibilityLabel = t(visible ? "hide" : "unhide");
  const toggleVisibility = () => onVisibility?.(!visible);
  const { can_compact, can_fork, can_restart_while_running } = agent.capabilities;
  const canRestart = can_restart_while_running || agent.status !== "running";
  const Selection = editing ? "div" : "button";

  return (
    <Popover.Root open={hoverOpen}>
    <ContextMenu
      onOpenChange={(open) => {
        if (open) {
          dismissHover();
        } else if (pendingRenameRef.current) {
          pendingRenameRef.current = false;
          startRename();
        }
      }}
    >
      <Popover.Anchor asChild>
      <ContextMenuTrigger asChild>
        <li className="agent-row-item group relative">
          <AgentRowPill depth={depth} active={active}>
            <Selection
              type={editing ? undefined : "button"}
              onClick={editing ? undefined : () => {
                dismissHover();
                onSelect();
              }}
              onMouseEnter={onMouseEnter}
              onMouseLeave={onMouseLeave}
              onContextMenu={dismissHover}
              className={cn(AGENT_ROW_SELECTION_CLASS,
                !editing && "relative before:absolute before:inset-x-0 before:-inset-y-1",
              )}
            >
              {!visible && <EyeOff role="img" aria-label={t("hidden")} className="size-3 shrink-0 opacity-60" />}
              {agent.availability?.reason.startsWith("launch_") && (
                <span className="shrink-0 rounded bg-destructive/15 px-1 text-[9px] text-destructive"
                  title={t("launchFailed")}>
                  {t("launchFailed")}
                </span>
              )}
              <span className={cn(FLEX_1, MIN_W_0, FLEX, FLEX_COL)}>
                {editing ? (
                  <span className={cn("items-center gap-1", MIN_W_0, FLEX)}>
                    <span className="text-xs shrink-0 select-none">#{agent.agent_id} ·</span>
                    <input
                      ref={renameInputRef}
                      autoFocus
                      autoComplete="off"
                      autoCorrect="off"
                      autoCapitalize="none"
                      spellCheck={false}
                      enterKeyHint="done"
                      data-form-type="other"
                      data-1p-ignore=""
                      data-lpignore="true"
                      value={draft}
                      aria-label={t("rename", { id: agent.agent_id })}
                      onChange={(e) => setDraft(e.target.value)}
                      onClick={(e) => e.stopPropagation()}
                      onBlur={submit}
                      onKeyDown={(e) => {
                        if (isImeComposition(e)) return;
                        if (e.key === "Enter") {
                          e.preventDefault();
                          submit();
                        } else if (e.key === "Escape") {
                          e.preventDefault();
                          setEditing(false);
                        }
                      }}
                      className={cn("bg-background border border-primary rounded px-1 py-0 text-xs pointer-coarse:text-base focus:outline-none h-5 pointer-coarse:h-6", MIN_W_0)}
                      placeholder={label ?? "Label"}
                    />
                  </span>
                ) : (
                  <span
                    className={cn("items-center gap-1", MIN_W_0, FLEX)}
                    onDoubleClick={(e) => {
                      e.stopPropagation();
                      startRename();
                    }}
                  >
                    <span
                      className={cn(
                        "truncate",
                        MIN_W_0,
                        !active && !visible && "opacity-65",
                      )}
                    >
                      {displayLabel}
                    </span>
                    {working ? <span className="sr-only">{t("statusWorking")}</span> : null}
                  </span>
                )}
              </span>
            </Selection>
            {!editing && (
              <>
                <RowActions pending={pending} />
                <div className={cn(FLEX, "shrink-0 items-center")}>
                  {onInspect && <RowActivity agent={agent} onInspect={(section) => {
                    dismissHover();
                    onInspect(section);
                  }} />}
                </div>
              </>
            )}
            <AgentRowWorkingSlot working={working} />
            {!editing && barLabel ? (
              <span
                role="img"
                aria-label={barLabel}
                title={barLabel}
                data-testid="attention-bar"
                className={cn(
                  ATTENTION_BAR_CLASS,
                  offline ? "bg-destructive" : "bg-meiva-sunset-orange",
                )}
              />
            ) : null}
          </AgentRowPill>
        </li>
      </ContextMenuTrigger>
      </Popover.Anchor>
      {hoverOpen ? (
        <AgentHoverCard agent={agent} displayLabel={displayLabel} />
      ) : null}
      <ContextMenuContent
        onCloseAutoFocus={(e) => {
          if (focusRenameOnCloseRef.current) {
            e.preventDefault();
            focusRenameOnCloseRef.current = false;
            renameInputRef.current?.focus();
          }
        }}
      >
        {/* onSelect hands Radix's Event to the callback; wrap the
            prompt-taking actions so the Event is not passed as a prompt. */}
        <ContextMenuItem
          onSelect={() => {
            pendingRenameRef.current = true;
            focusRenameOnCloseRef.current = true;
          }}
        >
          <Pencil /> {t("menuRename")}
        </ContextMenuItem>
        {onMarkUnread && (
          <ContextMenuItem onSelect={() => void markUnread()} disabled={markingUnread}>
            <Mail /> {t("menuMarkUnread")}
          </ContextMenuItem>
        )}
        {onVisibility && (
          <ContextMenuItem onSelect={toggleVisibility}>
            {visible ? <EyeOff /> : <Eye />} {visibilityLabel}
          </ContextMenuItem>
        )}
        {(canRestart || can_compact || can_fork) && <ContextMenuSeparator />}
        {canRestart && (
          <ContextMenuItem onSelect={restart} disabled={pending !== undefined}>
            <RotateCw /> {t("restart")}
          </ContextMenuItem>
        )}
        {can_compact && (
          <ContextMenuItem onSelect={onCompact} disabled={pending !== undefined}>
            <Shrink /> {t("compact")}
          </ContextMenuItem>
        )}
        {can_fork && (
          <>
            <ContextMenuItem onSelect={() => onFork()}>
              <GitFork /> {t("fork")}
            </ContextMenuItem>
            <ContextMenuItem onSelect={() => setForkOpen(true)}>
              <GitFork /> {t("forkWithPrompt")}
            </ContextMenuItem>
          </>
        )}
      </ContextMenuContent>
      {forkOpen && can_fork ? (
        <LazyPromptDialog
          open
          onOpenChange={setForkOpen}
          title={t("forkAgent")}
          description={t("forkAgentDesc")}
          placeholder={t("forkPromptPlaceholder")}
          submitLabel={t("fork")}
          onSubmit={onFork}
        />
      ) : null}
      </ContextMenu>
    </Popover.Root>
  );
}
