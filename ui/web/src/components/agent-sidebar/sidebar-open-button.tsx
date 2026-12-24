"use client";

import type { ReactNode } from "react";

import { visibleAgentTree } from "@/lib/agents/live-tree";
import { cn } from "@/lib/format/utils";
import { attentionStatus } from "@/lib/shared-copy";
import { useLiveChatView } from "@/lib/transport/transport-context";

import { SidebarIconButton } from "./icon-button";

// meiva:note
// Every control that opens a closed sidebar counts the rows the open one marks, by the row's own
// test (`attentionStatus`) over the rows the sidebar draws (`visibleAgentTree`, which leaves hidden
// Agents out), so the number and the marks cannot disagree.
// meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
function useWaitingAgentCount(): number {
  const agents = useLiveChatView()?.agents;
  if (!agents) return 0;
  return [...visibleAgentTree(agents).nodes.values()]
    .filter(({ link }) => attentionStatus(link.chat_view) !== null).length;
}

/** A button that opens the sidebar, carrying the number of Agents waiting for the user. */
export function SidebarOpenButton({ label, className, testid, onClick, children, ...rest }: {
  label: string;
  className?: string;
  testid?: string;
  onClick: () => void;
  children: ReactNode;
  "aria-pressed"?: boolean;
  "data-window-sidebar-restore"?: string;
}) {
  const waiting = useWaitingAgentCount();
  const name = waiting === 0 ? label : `${label}, ${waiting} ${waiting === 1 ? "agent" : "agents"} waiting for you`;
  return (
    <SidebarIconButton {...rest} label={name} testid={testid} onClick={onClick} className={cn("relative", className)}>
      {children}
      {waiting > 0 && (
        <span
          aria-hidden
          data-testid="sidebar-waiting-count"
          className="pointer-events-none absolute -right-1 -top-0.5 min-w-4 rounded-full bg-meiva-sunset-orange px-1 text-center text-[10px] font-semibold tabular-nums leading-4 text-white"
        >
          {waiting > 99 ? "99+" : waiting}
        </span>
      )}
    </SidebarIconButton>
  );
}
