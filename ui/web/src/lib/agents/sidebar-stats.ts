import { type UseQueryResult, useQuery } from "@tanstack/react-query";
import { useState } from "react";

import type { LiveHostUsage, StatsDashboard } from "../contracts/types";
import { useApi } from "../transport/transport-context";

export const STATS_WINDOWS = [0, 1, 6, 24, 72, 168, 720] as const;
export type StatsWindowHours = (typeof STATS_WINDOWS)[number];
export const STATS_WINDOW_LABELS: Record<StatsWindowHours, string> = {
  0: "5m",
  1: "1h",
  6: "6h",
  24: "24h",
  72: "3d",
  168: "7d",
  720: "30d",
};
export const STATS_WINDOW_DEFAULT: StatsWindowHours = 24;

export function useStatsWindow(): {
  windowHours: StatsWindowHours;
  setWindowHours: (h: StatsWindowHours) => void;
} {
  const [windowHours, setWindowHours] = useState<StatsWindowHours>(STATS_WINDOW_DEFAULT);
  return { windowHours, setWindowHours };
}

export function useStatsDashboard(windowHours: StatsWindowHours, open = true): {
  stats: StatsDashboard | LiveHostUsage | undefined;
  error: unknown;
  isFetching: boolean;
  refetch: UseQueryResult<StatsDashboard | LiveHostUsage>["refetch"];
} {
  const client = useApi();
  const { data, error, isFetching, refetch } = useQuery<StatsDashboard | LiveHostUsage>({
    queryKey: ["node", "status", "usage", windowHours],
    queryFn: ({ signal }) => {
      if (!client.nodeStatus) throw new Error("Current Agent Host usage is unavailable.");
      return client.nodeStatus.usage(windowHours, signal);
    },
    retry: 0,
    staleTime: 0,
    enabled: open,
  });
  const stats = isFetching || error ? undefined : data;
  return { stats, error, isFetching, refetch };
}
