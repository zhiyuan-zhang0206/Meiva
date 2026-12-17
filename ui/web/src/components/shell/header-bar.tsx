"use client";

// Top header bar — shows the current agent label and houses the sidebar
// hamburger (mobile). Navigation entries (Memory Graph / Fleet / Insights /
// Control) moved to the sidebar footer (2026-08-05, user ruling); the right-
// side children slot homes the Inspector toggle.

import { EyeOff, Menu } from "lucide-react";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";

import { attachNativeTitlebar } from "@/components/app/bridge";
import { SidebarIconButton } from "@/components/agent-sidebar/icon-button";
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
  // meiva:note
  // A control that belongs to the viewport's right edge rather than to the
  // centred conversation column: the home page passes the reopen control of a
  // collapsed right panel here (user 2026-10-20).
  // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
  pinnedRight?: ReactNode;
  children?: ReactNode;
  /** Timeline column cap — the bar floats above the timeline surface and
   *  its inner content aligns with the conversation column (user ruling
   *  2026-08-06). Absent = full width (mobile). */
  maxWidthCss?: string;
}

export function HeaderBar({ label, onUnhide, onOpenSidebar, pinnedRight, children, maxWidthCss }: Props) {
  const t = useTranslations("nav");
  const agentText = useTranslations("agentRow");

  return (
    <header
      ref={attachNativeTitlebar}
      className={cn(
        // Floating bar (user ruling 2026-08-06): absolute over the
        // full-bleed timeline surface, translucent + backdrop blur so the
        // timeline it covers shows through with a frosted-glass feel —
        // same treatment as the search button. The bar no longer reserves a
        // row; the timeline scrolls beneath it.
        "absolute inset-x-0 top-0 z-20 bg-background/80 backdrop-blur-md",
        "px-4 py-2 font-mono text-sm text-muted-foreground",
        BAR_DIVIDER_CLASS,
        BAR_HEIGHT_CLASS,
      )}
    >
      {pinnedRight ? (
        // meiva:note
        // Pinned to the bar, not to the conversation column: the column is capped
        // and centred, so an in-flow control rode to the middle of the viewport
        // and read as part of the timeline (same rule as the rail's restore
        // button, user 2026-10-20).
        // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
        <div className="hidden md:flex absolute right-2 top-1/2 -translate-y-1/2 items-center">
          {pinnedRight}
        </div>
      ) : null}
      <div
        style={maxWidthCss ? { maxWidth: maxWidthCss } : undefined}
        className={cn("mx-auto h-full w-full items-center justify-between gap-2", FLEX)}
      >
        <div className={cn("items-center gap-2", FLEX, MIN_W_0, FLEX_1)}>
          <SidebarIconButton
            onClick={onOpenSidebar}
            className="md:hidden relative -ml-1"
            label={t("openSidebar")}
          >
            <Menu className={ICON_SIZE_CLASS} />
          </SidebarIconButton>
          <span className="truncate">{label}</span>
          {onUnhide && (
            <button
              type="button"
              aria-label={agentText("unhideConversation")}
              title={agentText("unhideConversation")}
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
