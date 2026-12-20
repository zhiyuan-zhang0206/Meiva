"use client";

import { useQuery } from "@tanstack/react-query";

import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { InlineError } from "@/components/ui/inline-error";
import { Spinner } from "@/components/ui/spinner";
import type { NodeStatusObservation, NodeSystemStatus } from "@/lib/contracts/types";

import { useSectionVisible } from "@/app/control/visibility";
import { FLEX, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";
import { useApi } from "@/lib/transport/transport-context";
import { RETRY } from "@/lib/shared-copy";

export default function StatusPanel() {
  const client = useApi();
  const visible = useSectionVisible();
  const { data, isLoading, error, refetch } = useQuery<NodeSystemStatus>({
    queryKey: ["node", "status"],
    queryFn: ({ signal }) => client.nodeStatus.read(signal),
    refetchInterval: 15_000,
    enabled: visible,
  });

  if (isLoading) {
    return (
      <div data-settling="true" className={cn("justify-center py-12", FLEX)}>
        <Spinner className="size-6" />
      </div>
    );
  }
  if (error) {
    return (
      <div className="space-y-4">
        <div className={cn("p-8 justify-center", FLEX)}>
          <InlineError onRetry={() => void refetch()} retryLabel={RETRY}>
            {"Couldn't reach the gateway — retrying…"}
          </InlineError>
        </div>
      </div>
    );
  }
  if (!data) {
    return (
      <div className="space-y-4">
        <div className="p-8 text-center text-sm text-muted-foreground">
          No status data yet
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-4">
      {data.unavailable_hosts.length > 0 && (
        <p role="status" className="text-xs text-muted-foreground">
          {`Unavailable hosts: ${data.unavailable_hosts.join(", ")}`}
        </p>
      )}
      <MachinesCard machines={data.nodes} />
      <p className="text-xs text-muted-foreground">This view shows verified Node responses. Full cluster health, agent counts, and uptime are unavailable.</p>
    </div>
  );
}

type StatusTone = "ok" | "muted";

const TONE_TEXT: Record<StatusTone, string> = {
  ok: "text-green-600 dark:text-green-400",
  muted: "text-muted-foreground",
};

const TONE_DOT: Record<StatusTone, string> = {
  ok: "bg-green-500",
  muted: "bg-muted-foreground",
};

const NODE_STATE_LABELS = {
  responding: "responding",
  unavailable: "probe unavailable",
  unverified: "unverified",
  degraded: "degraded",
} as const;

const NODE_SERVICE_LABELS = {
  entry_gateway: "Entry gateway",
  local_agent_host: "Agent Host",
  agent_host_peer: "Agent Host peer",
} as const;

function NodeStatusText({ observation }: { observation: NodeStatusObservation }) {
  const tone = observation.state === "responding" ? "ok" : "muted";
  return (
    <div className="space-y-0.5">
      <span className={`inline-flex items-center gap-1.5 ${TONE_TEXT[tone]}`}>
        <span className={`size-1.5 rounded-full ${TONE_DOT[tone]}`} aria-hidden />
        {NODE_STATE_LABELS[observation.state]}
      </span>
      {observation.services.map(({ service, state }) => (
        <div key={service} className="text-muted-foreground">
          {NODE_SERVICE_LABELS[service]} · {NODE_STATE_LABELS[state]}
        </div>
      ))}
    </div>
  );
}

function MachinesCard({ machines }: { machines: readonly NodeStatusObservation[] }) {
  if (machines.length === 0) {
    return (
      <p className="py-4 text-xs text-muted-foreground">
        No status data yet
      </p>
    );
  }

  return (
    <div className={cn("rounded-md border border-border", OVERFLOW_HIDDEN)} data-testid="status-machines-card">
      <div className="border-b border-border px-3 py-2">
        <h3 className="text-sm font-semibold">Machines</h3>
      </div>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Host</TableHead>
            <TableHead>Status</TableHead>
            <TableHead>Agents</TableHead>
            <TableHead>Up since</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {machines.map((m) => (
            <TableRow key={m.node}>
              <TableCell className="font-medium">{m.node}</TableCell>
              <TableCell className="text-xs"><NodeStatusText observation={m} /></TableCell>
              <TableCell className="tabular-nums text-xs">—</TableCell>
              <TableCell className="text-xs text-muted-foreground">—</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </div>
  );
}
