"use client";

import { useQuery } from "@tanstack/react-query";

import type { NodeSystemStatus } from "@/lib/contracts/types";
import { useApi } from "@/lib/transport/transport-context";

// Each host runs its own release and nothing updates by itself, so say when they differ.
export function ReleaseDifferences() {
  const client = useApi();
  const { data } = useQuery<NodeSystemStatus>({
    queryKey: ["node", "status"],
    queryFn: ({ signal }) => client.nodeStatus.read(signal),
    refetchInterval: 15_000,
  });
  const running = (data?.nodes ?? []).flatMap(({ node, release }) => (release ? [{ node, release }] : []));
  if (new Set(running.map(({ release }) => release)).size < 2) return null;
  return (
    <p role="status" className="border-t border-border px-3 py-1.5 text-[11px] text-amber-600 dark:text-amber-400">
      {`Releases differ: ${running.map(({ node, release }) => `${node} ${release}`).join(", ")}`}
    </p>
  );
}
