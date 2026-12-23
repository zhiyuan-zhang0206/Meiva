"use client";

import { useLiveChatView } from "@/lib/transport/transport-context";

// Each host runs its own release and nothing updates by itself, so say when they differ.
export function ReleaseDifferences() {
  const releases = useLiveChatView()?.releases ?? {};
  const running = Object.entries(releases)
    .flatMap(([node, release]) => (release ? [{ node, release }] : []))
    .sort((left, right) => left.node.localeCompare(right.node));
  if (new Set(running.map(({ release }) => release)).size < 2) return null;
  return (
    <p role="status" className="border-t border-border px-3 py-1.5 text-[11px] text-amber-600 dark:text-amber-400">
      {`Releases differ: ${running.map(({ node, release }) => `${node} ${release}`).join(", ")}`}
    </p>
  );
}
