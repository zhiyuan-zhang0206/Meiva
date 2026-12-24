"use client";

// Top header bar — shows the current agent label and houses the sidebar
// hamburger (mobile). Navigation entries (Memory Graph / Fleet / Insights /
// Control) moved to the sidebar footer; the right-
// side children slot homes the Inspector toggle.

import { EyeOff, Menu, PanelLeft } from "lucide-react";
import type { ReactNode } from "react";

import { attachNativeTitlebar } from "@/components/app/bridge";
import { SidebarOpenButton } from "@/components/agent-sidebar/sidebar-open-button";
import { cn } from "@/lib/format/utils";
import {
  BAR_DIVIDER_CLASS,
  BAR_HEIGHT_CLASS,
  FLEX,
  FLEX_1,
  ICON_SIZE_CLASS,
  MIN_W_0,
} from "@/lib/layout/layout";

interface Props {
  label: string;
  onUnhide?: () => void;
  onOpenSidebar: () => void;
  sidebarCollapsed?: boolean;
  onToggleSidebar?: () => void;
  // meiva:note
  // A control that belongs to the viewport's right edge rather than to the
  // centred conversation column: the home page passes the reopen control of a
  // collapsed right panel here.
  // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
  pinnedRight?: ReactNode;
  children?: ReactNode;
  /** Timeline column cap — the bar floats above the timeline surface and
   *  its inner content aligns with the conversation column. Absent = full width (mobile). */
  maxWidthCss?: string;
}

export function HeaderBar({ label, onUnhide, onOpenSidebar, sidebarCollapsed, onToggleSidebar, pinnedRight, children, maxWidthCss }: Props) {

  return (
    <header
      ref={attachNativeTitlebar}
      data-window-leading-header={sidebarCollapsed ? "" : undefined}
      className={cn(
        // Floating bar: absolute over the
        // full-bleed timeline surface, translucent + backdrop blur so the
        // timeline it covers shows through with a frosted-glass feel —
        // same treatment as the search button. The bar no longer reserves a
        // row; the timeline scrolls beneath it.
        "absolute inset-x-0 top-0 z-20 bg-background/80 backdrop-blur-md",
        "px-4 font-mono text-sm text-muted-foreground",
        BAR_DIVIDER_CLASS,
        BAR_HEIGHT_CLASS,
      )}
    >
      {sidebarCollapsed && onToggleSidebar ? (
        // meiva:note
        // While the left sidebar is collapsed its restore button belongs to the viewport's
        // left edge, not to the centred conversation column: the column is capped and
        // centred, so an in-flow button rode toward the middle of a wide viewport and read
        // as part of the timeline. The label keeps a matching inset so
        // the two never collide at narrow desktop widths.
        // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
        <SidebarOpenButton
          data-window-sidebar-restore=""
          onClick={onToggleSidebar}
          className="hidden md:inline-flex absolute left-2 top-1/2 -translate-y-1/2"
          label="Show sidebar"
          aria-pressed={false}
          testid="sidebar-toggle"
        >
          <PanelLeft aria-hidden className={ICON_SIZE_CLASS} />
        </SidebarOpenButton>
      ) : null}
      {pinnedRight ? (
        // meiva:note
        // Pinned to the bar, not to the conversation column: the column is capped
        // and centred, so an in-flow control rode to the middle of the viewport
        // and read as part of the timeline (same rule as the rail's restore
        // button).
        // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
        <div className="hidden md:flex absolute right-2 top-1/2 -translate-y-1/2 items-center">
          {pinnedRight}
        </div>
      ) : null}
      <div
        style={maxWidthCss ? { maxWidth: maxWidthCss } : undefined}
        className={cn("mx-auto h-full w-full items-center justify-between gap-2", FLEX)}
      >
        <div className={cn("items-center gap-2", FLEX, MIN_W_0, FLEX_1, sidebarCollapsed && "md:pl-8")}>
          <SidebarOpenButton
            onClick={onOpenSidebar}
            className="md:hidden relative -ml-1"
            label={"Open sidebar"}
          >
            <Menu className={ICON_SIZE_CLASS} />
          </SidebarOpenButton>
          <span className="truncate">{label}</span>
          {onUnhide && (
            <button
              type="button"
              aria-label={"Hidden agent. Click to unhide."}
              title={"Hidden agent. Click to unhide."}
              className="shrink-0 rounded p-1 opacity-75 hover:bg-sidebar-accent hover:opacity-100 focus-visible:outline-ring"
              onClick={onUnhide}
            >
              <EyeOff className={ICON_SIZE_CLASS} aria-hidden />
            </button>
          )}
        </div>
        <div className={cn("items-center gap-2", FLEX)}>{children}</div>
      </div>
    </header>
  );
}
