"use client";

// Top header bar — shows the current agent label and houses the sidebar
// hamburger (mobile). Navigation entries (Memory Graph / Fleet / Insights /
// Control) moved to the sidebar footer (2026-08-05, user ruling); the right-
// side children slot homes the Alerts badge and Inspector toggle.

import { EyeOff, Menu, PanelLeft } from "lucide-react";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";

import { attachNativeTitlebar } from "@/components/app/bridge";
import { SidebarIconButton } from "@/components/agent-sidebar/icon-button";
import { AlertsCountPill, useAlertsLabel } from "@/components/notifications/alerts-badge";
import type { LiveAgentStatus } from "@/lib/contracts/types";
import { harnessDisplayName } from "@/lib/harness/harness";
import type { AlertsSignal } from "@/lib/notifications/use-firing-alerts";
import { cn } from "@/lib/format/utils";
import {
  BAR_DIVIDER_CLASS,
  BAR_HEIGHT_CLASS,
  FLEX,
  FLEX_1,
  ICON_SIZE_CLASS,
  MIN_W_0,
} from "@/lib/layout/layout";

export interface ExternalHeaderInfo {
  readonly harness: string;
  readonly host: string;
  readonly status: LiveAgentStatus;
  readonly unreadCount: number;
  readonly clientName?: string | null;
}

interface Props {
  label: string;
  external?: ExternalHeaderInfo;
  onUnhide?: () => void;
  onOpenSidebar: () => void;
  sidebarCollapsed: boolean;
  onToggleSidebar: () => void;
  // meiva:note
  // The firing-alert signal (a count, or "status unknown" while Grafana is unreachable), so a closed sidebar keeps the one signal the expanded
  // sidebar shows at the head of its icon row: with the rail collapsed on desktop, or the
  // drawer closed on a phone, the icon row is gone and an unreviewed P0 would be invisible
  // (user 2026-10-21). It rides the restore button on desktop and the menu button on a
  // phone, and each button's label names it, so the closed state stays quiet but not blind.
  // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
  alerts?: AlertsSignal;
  // meiva:note
  // Exact unread-agent + unanswered-question total, only shown on the phone.
  mobileAttentionCount?: number | null;
  mobileAttentionState?: "ready" | "loading" | "error";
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

export function HeaderBar({ label, external, onUnhide, onOpenSidebar, sidebarCollapsed, onToggleSidebar, alerts = null, mobileAttentionCount = 0, mobileAttentionState = "ready", pinnedRight, children, maxWidthCss }: Props) {
  const t = useTranslations("nav");
  const agentText = useTranslations("agentRow");
  const sidebarT = useTranslations("sidebar");
  const alertsLabel = useAlertsLabel();
  const attentionCount = mobileAttentionCount ?? 0;

  // meiva:note
  // While the sidebar is collapsed its restore button belongs to the viewport's
  // left edge, not to the centred conversation column: the column is capped and
  // centred, so an in-flow button rode to x=320 of a 1440 viewport and read as
  // if it belonged to the text (user 2026-10-20). It is pinned to the bar and
  // the label keeps a matching inset, so the two never collide at narrow widths.
  // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
  return (
    <header
      ref={attachNativeTitlebar}
      data-window-leading-header={sidebarCollapsed || undefined}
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
      {sidebarCollapsed ? (
        <SidebarIconButton
          data-window-sidebar-restore
          onClick={onToggleSidebar}
          className="hidden md:inline-flex absolute left-2 top-1/2 -translate-y-1/2"
          label={
            alerts !== null
              ? `${sidebarT("showSidebar")}, ${alertsLabel(alerts)}`
              : sidebarT("showSidebar")
          }
          aria-pressed={false}
          testid="sidebar-toggle"
        >
          <PanelLeft className={ICON_SIZE_CLASS} />
          {alerts !== null ? (
            <AlertsCountPill signal={alerts} testId="sidebar-toggle-alert-count" />
          ) : null}
        </SidebarIconButton>
      ) : null}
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
        <div className={cn("items-center gap-2", FLEX, MIN_W_0, FLEX_1, sidebarCollapsed && "md:pl-8")}>
          <SidebarIconButton
            onClick={onOpenSidebar}
            className="md:hidden relative -ml-1"
            label={
              alerts !== null
                ? `${t("openSidebar")}, ${alertsLabel(alerts)}`
                : mobileAttentionState !== "ready"
                  ? `${t("openSidebar")}, ${t(mobileAttentionState === "error" ? "attentionUnavailable" : "attentionLoading")}`
                : attentionCount > 0
                  ? `${t("openSidebar")}, ${t("pendingAttention", { count: attentionCount })}`
                  : t("openSidebar")
            }
          >
            <Menu className={ICON_SIZE_CLASS} />
            {alerts !== null ? (
              <AlertsCountPill signal={alerts} testId="mobile-sidebar-alert-count" />
            ) : mobileAttentionState !== "ready" ? (
              <span data-testid="mobile-sidebar-attention-unknown" className="absolute -right-0.5 -top-0.5 rounded-full bg-muted px-1 text-[10px] font-semibold leading-4 text-muted-foreground">
                {mobileAttentionState === "error" ? "?" : "…"}
              </span>
            ) : attentionCount > 0 ? (
              <span data-testid="mobile-sidebar-attention-count" className="absolute -right-0.5 -top-0.5 rounded-full bg-meiva-sunset-orange px-1 text-[10px] font-semibold tabular-nums leading-4 text-white">
                {attentionCount > 99 ? "99+" : attentionCount}
              </span>
            ) : null}
          </SidebarIconButton>
          <span className="truncate">{label}</span>
          {external && <ExternalHeaderBadges external={external} />}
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

function ExternalHeaderBadges({ external }: { external: ExternalHeaderInfo }) {
  const t = useTranslations("agentRow");
  const statusKey = external.status === "running"
    ? "statusWorking"
    : external.status === "online"
      ? "statusOnline"
      : "statusIdling";
  return (
    <span className="hidden sm:inline-flex items-center gap-1.5 shrink-0 text-[11px] leading-none">
      <span
        data-testid="header-external-badge"
        className="rounded bg-sidebar-accent px-1.5 py-0.5 font-medium text-foreground/80"
      >
        {t("externalBadge")} · {harnessDisplayName(external.harness)}
      </span>
      <span
        data-testid="header-external-host"
        className="rounded border border-border/70 px-1.5 py-0.5 text-muted-foreground"
      >
        {external.host}
      </span>
      <span data-testid="header-external-status" className="text-muted-foreground">
        {t(statusKey)}
      </span>
      {external.unreadCount > 0 && (
        <span
          data-testid="header-unread-count"
          className="rounded-full bg-meiva-sunset-orange px-1.5 py-0.5 text-[10px] font-semibold tabular-nums text-white"
        >
          {t("unreadCount", { count: external.unreadCount })}
        </span>
      )}
    </span>
  );
}
