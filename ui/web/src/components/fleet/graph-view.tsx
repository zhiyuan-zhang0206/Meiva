// Graph View — the force-directed alternative to the fleet task tree.
//
// Where the tree shows one relationship (spawn/fork lineage as nesting), this
// view renders the whole weighted relationship graph: spawn/fork lineage as
// structural springs, plus aggregated agent-to-agent message traffic as weaker
// springs whose pull (and on-screen opacity) scales with the edge weight. Node
// size encodes cumulative token consumption (log scale). When an
// intermediate parent is absent, descendants connect to their nearest graph ancestor.
//
// Rendering / interaction / parameters live in the shared ForceGraph (see
// force-graph.tsx) — this module is a thin wrapper: it fetches the fleet graph,
// adapts it to the shared node/edge model, and adds the time-window selector +
// empty states.
//
// The shared live-roster read includes precisely the ancestor links needed
// by live nodes, including on a direct /fleet navigation.

"use client";

import type { Route } from "next";
import { useTranslations } from "next-intl";
import { useCallback, useEffect, useMemo, useState } from "react";

import { WindowSelect } from "@/components/agents/window-select";
import { InlineError } from "@/components/ui/inline-error";
import { Spinner } from "@/components/ui/spinner";
import { STATS_WINDOW_LABELS, STATS_WINDOWS, type StatsWindowHours } from "@/lib/agents/sidebar";
import { displayAgentStatus, type DisplayAgentStatus } from "@/lib/contracts/types";
import { useFleetGraph } from "@/lib/fleet/use-fleet-graph";
import { useAgentRoster } from "@/lib/agents/use-agents";

import {
  useForceParams,
} from "./force-controls";
import { ForceGraph } from "./force-graph";
import type { ForceGraphEdge, ForceGraphNode } from "./force-graph-geometry";
import { agentStatusKey } from "./presentation/labels";
import { FLEX, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";

const STATUS_TEXT: Record<DisplayAgentStatus, string> = {
  running: "text-sky-500",
  idling: "text-emerald-500",
};
// Per-day decay constant for the edge weight (see the backend formula). Held as a
// constant for now; an advanced settings panel to tune it is deferred.
const DECAY_LAMBDA = 0.5;

function parentIdOf(spawner: string): number | null {
  if (!spawner.startsWith("agent:")) return null;
  const n = Number(spawner.slice("agent:".length));
  return Number.isFinite(n) ? n : null;
}

interface LineageAgentInfo {
  readonly spawner: string;
  readonly fork_source_agent_id?: number | null;
}

/**
 * Walk up the lineage chain to find the nearest ancestor present in the graph.
 * Mirrors the re-parenting in agent-tree.ts.
 */
function findNearestGraphAncestor(
  agentId: number,
  byId: Map<number, LineageAgentInfo>,
  nodeIds: Set<number>,
): number | null {
  let currId = agentId;
  const visited = new Set<number>();

  for (;;) {
    if (visited.has(currId)) break;
    visited.add(currId);

    const node = byId.get(currId);
    if (!node) break;

    const parentId = node.fork_source_agent_id ?? parentIdOf(node.spawner);

    if (parentId == null) break;

    if (nodeIds.has(parentId)) {
      return parentId;
    }

    currId = parentId;
  }

  return null;
}

export function GraphView({
  selectedAgentId,
  onSelectAgent,
  navigate,
}: {
  selectedAgentId: number | null;
  onSelectAgent: (id: number | null) => void;
  navigate: (href: Route) => void;
}) {
  const t = useTranslations("fleet.graph");



  // Time window for node score + edge events (default 24h). Local to the graph
  // view (not synced to user settings yet — rapid window hopping is common).
  const [windowHours, setWindowHours] = useState<StatsWindowHours>(24);

  // User-tunable force-layout knobs (DB-backed: display.graph_force_params).
  const { params: forceParams, setParams: setForceParams, reset: resetForceParams } =
    useForceParams();

  const { graph, loading, error } = useFleetGraph({
    hours: windowHours,
    decayLambda: DECAY_LAMBDA,
  });

  const { data: roster, isLoading: rosterPending } = useAgentRoster();
  const liveRoster = roster?.agents;
  const ancestors = roster?.ancestors;

  const statusLabels: Record<DisplayAgentStatus, string> = useMemo(
    () => ({
      running: t("running"),
      idling: t("idling"),
    }),
    [t],
  );

  const nodeIds = useMemo(
    () => new Set(graph.nodes.map((n) => n.agent_id)),
    [graph.nodes],
  );

  const lineageById = useMemo(() => {
    const map = new Map<number, LineageAgentInfo>();
    for (const a of liveRoster ?? []) {
      map.set(a.agent_id, a);
    }
    for (const a of ancestors ?? []) {
      map.set(a.agent_id, a);
    }
    for (const n of graph.nodes) {
      if (!map.has(n.agent_id)) {
        map.set(n.agent_id, n);
      }
    }
    return map;
  }, [liveRoster, ancestors, graph.nodes]);

  // Adapt the fleet graph to the shared node/edge model.
  const nodes = useMemo<ForceGraphNode[]>(
    () =>
      graph.nodes.map((n) => ({
        id: n.agent_id,
        label: n.label,
        status: displayAgentStatus(n.status),
        score: n.node_score,
        pulse: false,
      })),
    [graph.nodes],
  );

  // The backend returns one edge per event kind (spawn / fork / resurrect /
  // message), and every non-message kind collapses to "lineage" here — so a
  // pair that fired several kinds would otherwise produce DUPLICATE React keys
  // (`${from}-${to}-${kind}`) downstream. Duplicate keys make React's
  // reconciliation leave orphaned <line> nodes behind on every layout tick:
  // stale copies of the same edge accumulate at old coordinates, floating in
  // space and overlapping (the "extra dangling edges" bug). Merge the lineage
  // family into one solid edge per pair — strongest weight wins.
  const edges = useMemo<ForceGraphEdge[]>(() => {
    const byPair = new Map<string, ForceGraphEdge>();

    // 1. Process telemetry/Loki edges between graph nodes.
    for (const e of graph.edges) {
      const from = e.from_agent;
      const to = e.to_agent;
      if (!nodeIds.has(from) || !nodeIds.has(to)) continue;
      const key = e.event_type === "message" ? `m:${from}:${to}` : `l:${from}:${to}`;
      const existing = byPair.get(key);
      if (!existing) {
        byPair.set(key, {
          from,
          to,
          kind: e.event_type === "message" ? "message" : "lineage",
          weight: e.weight,
        });
      } else {
        byPair.set(key, {
          from,
          to,
          kind: existing.kind,
          weight: Math.max(existing.weight, e.weight),
        });
      }
    }

    // 2. Connect each node to its nearest graph ancestor across missing nodes.
    for (const node of graph.nodes) {
      const ancestorId = findNearestGraphAncestor(
        node.agent_id,
        lineageById,
        nodeIds,
      );
      if (ancestorId != null && nodeIds.has(ancestorId)) {
        const key = `l:${ancestorId}:${node.agent_id}`;
        const existing = byPair.get(key);
        if (!existing) {
          byPair.set(key, {
            from: ancestorId,
            to: node.agent_id,
            kind: "lineage",
            weight: 2.0,
          });
        } else {
          byPair.set(key, {
            from: ancestorId,
            to: node.agent_id,
            kind: existing.kind,
            weight: Math.max(existing.weight, 2.0),
          });
        }
      }
    }

    return [...byPair.values()];
  }, [graph.edges, graph.nodes, nodeIds, lineageById]);

  // Paint gate: hold the canvas at its empty state until the cold roster load
  // has settled (rosterPending above), so the first paint is final.
  const paintedNodes: ForceGraphNode[] = rosterPending ? [] : nodes;
  const paintedEdges: ForceGraphEdge[] = rosterPending ? [] : edges;

  // meiva:note
  // When the selected agent disappears from the graph — clear the stale
  // selection so the canvas and selection stay in sync. A graph that has not answered yet holds no
  // nodes at all, so clearing then would drop the selection a cold load or a deep link just set:
  // only a load with data or a failure can prove the agent is gone.
  useEffect(() => {
    if (loading || error) return;
    if (
      selectedAgentId != null &&
      !nodes.some((n) => n.id === selectedAgentId)
    ) {
      onSelectAgent(null);
    }
  }, [loading, error, nodes, selectedAgentId, onSelectAgent]);

  // Instant hover card — the shared canvas shows it the moment the cursor
  // enters a node (replacing the delayed native <title>): identity, status
  // and the activity score that drives node size.
  const agentHoverCard = useCallback(
    (node: ForceGraphNode) => {
      const statusKey = agentStatusKey(node.status);
      return (
        <div className="w-52 rounded-lg border border-border bg-popover/95 p-3 shadow-xl backdrop-blur">
          <p className="line-clamp-2 break-words text-xs font-semibold leading-snug text-popover-foreground">
            {node.label ?? t("unlabeledAgent")}
          </p>
          <p className="mt-0.5 text-[10px] tabular-nums text-muted-foreground">
            {t("agent", { id: node.id })}
          </p>
          <div className="mt-2 space-y-1 text-[11px]">
            <p className={cn("items-center gap-1.5", FLEX)}>
              <span
                // meiva:note
                // Narrow the canvas status through the display vocabulary: a known status
                // reads its colour and label, and an unknown one shows neither.
                // meiva:link ui/web/src/docs/frontend-components/fleet-view.md
                className={cn(
                  "size-2 rounded-full bg-current",
                  statusKey === null ? "text-slate-400" : STATUS_TEXT[statusKey],
                )}
              />
              {statusKey === null ? null : statusLabels[statusKey]}
            </p>
            <p className="text-muted-foreground">
              {t("activityScore", { score: `${(node.score / 1_000_000).toFixed(2)}M` })}
            </p>
          </div>
      </div>
      );
    },
    [statusLabels, t],
  );

  return (
    <div className={cn("relative h-full w-full", OVERFLOW_HIDDEN)}>
      <ForceGraph
        nodes={paintedNodes}
        edges={paintedEdges}
        statusText={STATUS_TEXT}
        selectedId={selectedAgentId}
        onSelect={onSelectAgent}
        onOpen={(id) => navigate(`/?agent_id=${id}`)}
        params={forceParams}
        setParams={setForceParams}
        resetParams={resetForceParams}
        hoverCard={agentHoverCard}
        statsText={t("stats", { nodes: paintedNodes.length, edges: paintedEdges.length })}
        legend={
          <div aria-label={t("legend")} className="space-y-1">
            <div className="grid grid-cols-2 gap-x-3 gap-y-0.5">
              {(
                [
                  "running",
                  "idling",
                ] as const
              ).map((status) => (
                <span key={status} className={cn("items-center gap-1.5", FLEX)}>
                  <span className={cn("size-2 rounded-full bg-current", STATUS_TEXT[status])} />
                  {statusLabels[status]}
                </span>
              ))}
            </div>
          </div>
        }
        ariaLabel={t("ariaLabel")}
        overlayLeft={
          <WindowSelect
            value={String(windowHours)}
            options={STATS_WINDOWS.map((h) => ({ value: String(h), label: STATS_WINDOW_LABELS[h] }))}
            onChange={(v) => {
              const next = STATS_WINDOWS.find((hours) => String(hours) === v);
              if (next !== undefined) setWindowHours(next);
            }}
            ariaLabel={t("window")}
            className="cursor-pointer rounded border border-border bg-background/80 px-1.5 py-0.5 text-[10px] text-muted-foreground backdrop-blur hover:text-foreground focus:outline-none focus:ring-1 focus:ring-ring"
          />
        }
      />
      {/* Backend degradation markers (stale snapshot age, telemetry lag,
          truncation) are deliberately NOT rendered: the graph shows its
          agents/edges or the neutral empty state, and these signals go to
          internal alerting instead of the user surface (user ruling
          2026-09-18, task #3893). */}
      {paintedNodes.length === 0 ? (
        loading || rosterPending ? (
          <span className={cn("absolute inset-0 items-center justify-center", FLEX)}>
            <Spinner className="size-5" label={t("loading")} />
          </span>
        ) : error ? (
          <div className={cn("absolute inset-0 items-center justify-center", FLEX)}>
            <InlineError>{t("unavailable")}</InlineError>
          </div>
        ) : (
          <p className={cn("absolute inset-0 items-center justify-center text-xs text-muted-foreground", FLEX)}>
            {t("empty")}
          </p>
        )
      ) : null}
    </div>
  );
}
