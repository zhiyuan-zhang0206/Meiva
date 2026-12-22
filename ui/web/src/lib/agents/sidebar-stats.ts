import { keepPreviousData, type UseQueryResult, useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { STATS_WINDOW_HOURS } from "../contracts/constants-generated";
import type { LiveHostUsage, StatsWindowHours } from "../contracts/types";
import { useApi } from "../transport/transport-context";

export const STATS_WINDOWS = STATS_WINDOW_HOURS;
export type { StatsWindowHours };
export const STATS_WINDOW_LABELS: Record<StatsWindowHours, string> = {
  0: "5m",
  1: "1h",
  6: "6h",
  24: "24h",
  72: "3d",
  168: "7d",
  720: "30d",
};
const STATS_WINDOW_DEFAULT: StatsWindowHours = 24;

export function useStatsWindow(): {
  windowHours: StatsWindowHours;
  setWindowHours: (h: StatsWindowHours) => void;
} {
  const [windowHours, setWindowHours] = useState<StatsWindowHours>(STATS_WINDOW_DEFAULT);
  return { windowHours, setWindowHours };
}

export function useStatsDashboard(windowHours: StatsWindowHours, open = true): {
  stats: LiveHostUsage | undefined;
  error: unknown;
  isFetching: boolean;
  refetch: UseQueryResult<LiveHostUsage>["refetch"];
} {
  const client = useApi();
  const { data, error, isFetching, refetch } = useQuery<LiveHostUsage>({
    queryKey: ["node", "status", "usage", windowHours],
    queryFn: ({ signal }) => client.nodeStatus.usage(windowHours, signal),
    retry: 0,
    staleTime: 0,
    enabled: open,
    // meiva:note
    // The last snapshot keeps the panel's rows in place while another window loads; every value
    // cell shows a spinner meanwhile (`isFetching`), so no old number is read as the new one.
    // meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
    placeholderData: keepPreviousData,
  });
  const stats = error ? undefined : data;
  return { stats, error, isFetching, refetch };
}
