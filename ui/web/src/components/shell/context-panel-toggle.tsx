"use client";

import { PanelRight } from "lucide-react";
import { useTranslations } from "next-intl";

import { SidebarIconButton } from "@/components/agent-sidebar/icon-button";
import { ICON_SIZE_CLASS } from "@/lib/layout/layout";

// meiva:note
// The collapsed right panel reopens from the same right-panel glyph its own header
// uses to close it, mirroring the left sidebar's PanelLeft (user ruling 2026-11-20).
// meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
export function ContextPanelToggle({ open, onToggle }: { open: boolean; onToggle: () => void }) {
  const t = useTranslations("sidebar");
  return (
    <SidebarIconButton
      onClick={onToggle}
      label={t(open ? "hideContextPanel" : "showContextPanel")}
      aria-pressed={open}
      testid="context-panel-toggle"
      className={open ? "text-foreground" : undefined}
    >
      <PanelRight aria-hidden className={ICON_SIZE_CLASS} />
    </SidebarIconButton>
  );
}
