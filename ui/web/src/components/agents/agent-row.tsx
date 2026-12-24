// meiva:note
// Tree-guide: a 1px vertical line per depth level (absolutely positioned,
// full row height), drawn only for ancestors that are not the last child —
// visually equivalent to the GitHub file tree. No ├/└ glyphs; hierarchy
// is expressed through indent + vertical lines, cleaner than ASCII.
// Default grey, no active / hover highlight swap (we tried path-stem
// highlighting, but it stole focus visually; the active row's background highlight is
// already distinctive enough).

import { CloudOff } from "lucide-react";
import type { ComponentProps, HTMLAttributes, ReactNode } from "react";

import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import { WorkingRing } from "@/components/ui/working-ring";

export {
  AgentHoverContent,
  AgentHoverDetails,
  AgentHoverGroup,
  AgentModelDetails,
  CurrentAgentHoverCard,
  LIVE_LIVENESS_LABELS,
  useAgentRowHover,
} from "./agent-hover-card";

/** Per-level indent (px). 14 = 1px guide line + surrounding spacing. */
const INDENT = 14;
const MAX_VISIBLE_DEPTH = 4;
// meiva:note
// The guide aligns with the center of its ancestor's left marker when visible
// (4px row item padding + 6px pill padding + 3px marker radius).
const BAR_X_BASE = 13;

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

/** The name of an `AgentRow`: a button when it opens something, plain text otherwise, and the
 *  same to look at either way. `state` is read out after the name. */
export function AgentRowName({ dimmed = false, state, className, children, onClick, ...props }: HTMLAttributes<HTMLElement> & {
  dimmed?: boolean;
  state?: string | null;
}) {
  const shared = {
    ...props,
    // The hit area reaches the pill's edges, above and below the text.
    className: cn(AGENT_ROW_SELECTION_CLASS, "relative before:absolute before:inset-x-0 before:-inset-y-1", className),
    children: (
      <>
        <span className={cn("truncate", MIN_W_0, dimmed && "opacity-60")}>{children}</span>
        {state ? <span className="sr-only">{state}</span> : null}
      </>
    ),
  };
  return onClick ? <button type="button" onClick={onClick} {...shared} /> : <span {...shared} />;
}

// meiva:note
// Every row ends in a reserved 12px slot whether or not the agent is working, and the working
// ring lights inside it. A list that marks attention keeps room right of the slot for its
// `AttentionMark`, so the row's right edge reads: activity icons, ring, attention mark.
// Starting or stopping work moves nothing: titles, activity icons and the mark keep their place,
// and the rings of all working rows share one column. A row whose Host does not answer shows that
// in the same slot instead: whether its Agent works is not known.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
function AgentRowWorkingSlot({ working, unanswered, barRoom }: { working: boolean; unanswered: boolean; barRoom: boolean }) {
  return (
    <span aria-hidden data-testid="working-slot" className={cn("ml-1 grid size-3 shrink-0 place-items-center text-muted-foreground", barRoom && "mr-2")}>
      {unanswered ? <CloudOff data-testid="unanswered-mark" className="size-3" /> : working ? <WorkingRing className="size-3" /> : null}
    </span>
  );
}

// Out of flow, centered between the working slot and the row item's right edge: that 18px is the
// slot's 8px margin, the pill's 6px padding and the row item's 4px padding.
const ATTENTION_CLASS = "pointer-events-none absolute top-1/2 -translate-y-1/2";

// Drawn to sit beside the bar: the same round ends, on the same axis (both centers are 9.25px from
// the row item's right edge), and 13px high because a round top level with the bar's looks taller.
function QuestionGlyph() {
  return (
    <svg aria-hidden width="7.8" height="13" viewBox="0 0 7.8 13" fill="none" className="block">
      <path d="M1 3.9a2.9 2.9 0 0 1 5.8 0c0 2.75-2.9 2.75-2.9 4v.5" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
      <circle cx="3.9" cy="11.8" r="1.2" fill="currentColor" />
    </svg>
  );
}

/** Why a row asks for the user: a question mark for an open question, a bar for anything else. */
export function AttentionMark({ question, label }: { question: boolean; label: string }) {
  return (
    <span
      role="img"
      aria-label={label}
      title={label}
      data-testid={question ? "attention-question" : "attention-bar"}
      className={cn(
        ATTENTION_CLASS,
        question ? "right-[5.35px] text-meiva-sunset-orange" : "right-[8px] h-3.5 w-[2.5px] rounded-full bg-meiva-sunset-orange",
      )}
    >
      {question ? <QuestionGlyph /> : null}
    </span>
  );
}

/** One row of an Agent list, drawn alike by the sidebar and the Descendants tree: indent guides,
 *  the name (`children`), activity icons and the working slot. Other props go to the row item, so
 *  a popover or context menu can anchor to it. A list that marks attention passes `attentionBar`
 *  as a node or `null`; one that never does omits it and keeps no room for the mark. */
export function AgentRow({
  depth,
  active = false,
  editing = false,
  activity,
  working,
  unanswered = false,
  attentionBar,
  className,
  children,
  ...item
}: ComponentProps<"div"> & {
  depth: number;
  active?: boolean;
  editing?: boolean;
  activity?: ReactNode;
  working: boolean;
  unanswered?: boolean;
  attentionBar?: ReactNode;
}) {
  const visibleDepth = Math.min(depth, MAX_VISIBLE_DEPTH);
  return (
    <div {...item} className={cn("agent-row-item relative", className)}>
      <TreeGuides depth={visibleDepth} />
      <div
        className={cn(
          FLEX, "agent-row-pill w-full items-center pr-1.5 font-mono text-xs leading-4",
          active && "agent-row-pill-active bg-sidebar-accent text-sidebar-accent-foreground",
          editing && "agent-row-pill-editing",
        )}
        style={{ paddingLeft: `min(${6 + visibleDepth * INDENT}px, 30%)` }}
      >
        {children}
        {activity}
        <AgentRowWorkingSlot working={working} unanswered={unanswered} barRoom={attentionBar !== undefined} />
        {attentionBar}
      </div>
    </div>
  );
}
