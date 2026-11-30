import { useCallback } from "react";

import { useUserSettings } from "../state/use-user-settings";

// Collapse remains DB-backed (display.sidebar_collapsed) and syncs across
// frontends within a session, but resets to expanded on every entry (#723).
// The reset waits for settings to load in the stable HomeShell owner.
export function useSidebarCollapsed(): {
  collapsed: boolean;
  setCollapsed: (c: boolean) => void;
  isLoading: boolean;
} {
  const { settings, setSetting, isLoading } = useUserSettings();
  const collapsed = settings["display.sidebar_collapsed"] === true;
  const setCollapsed = useCallback(
    (c: boolean) => setSetting("display.sidebar_collapsed", c),
    [setSetting],
  );
  return { collapsed, setCollapsed, isLoading };
}

export {
  STATS_WINDOW_DEFAULT,
  STATS_WINDOW_LABELS,
  STATS_WINDOWS,
  useStatsDashboard,
  useStatsWindow,
  type StatsWindowHours,
} from "./sidebar-stats";

// meiva:note
// Relative time formatting for sidebar rows (and, transitively, every other
// consumer of this re-export — alerts). The exact date is in
// the hover tooltip (ISO string passed as title). Delegates to the shared
// helper (`@/lib/time`) so this and every other relative-time surface in the
// app read the same wording scheme (tz audit, 2026-08: this used to be one
// of 5 independently-drifted implementations).
export { formatRelative as formatRelativeTime } from "../format/time";
