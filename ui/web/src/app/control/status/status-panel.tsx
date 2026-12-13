"use client";

import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, ArrowUpRight } from "lucide-react";
import { useTranslations } from "next-intl";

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
import { useWallDate } from "@/lib/format/now/use-wall-date";
import { formatRelative } from "@/lib/format/time";
import type { MachineStatus, NodeStatusObservation, NodeSystemStatus, SystemStatus } from "@/lib/contracts/types";
import { SYSTEM_STATUS_QUERY_KEY } from "@/lib/notifications/use-cluster-health";
import { GRAFANA_FIRING_ALERTS_URL } from "@/lib/notifications/use-firing-alerts";
import { API_BASE } from "@/lib/transport/api";

import { useSectionVisible } from "@/app/control/visibility";
import { FLEX, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { cn } from "@/lib/format/utils";
import { useApi, useFrozenChat } from "@/lib/transport/transport-context";

const OPS_DASHBOARD_URL = `${API_BASE}/grafana/d/meiva-ops-main?from=now-24h&to=now`;

export default function StatusPanel() {
  const client = useApi();
  const frozen = useFrozenChat();
  const t = useTranslations("insights.status");
  const tCommon = useTranslations("common");
  const visible = useSectionVisible();
  const { data, isLoading, error, refetch } = useQuery<SystemStatus | NodeSystemStatus>({
    queryKey: frozen ? ["node", "status"] : SYSTEM_STATUS_QUERY_KEY,
    queryFn: ({ signal }) => {
      if (!frozen) return client.getSystemStatus();
      if (!client.nodeStatus) throw new Error("Node Status is unavailable.");
      return client.nodeStatus.read(signal);
    },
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
  if (error && !data) {
    return (
      <div className="space-y-4">
        <div className={cn("p-8 justify-center", FLEX)}>
          <InlineError onRetry={() => void refetch()} retryLabel={tCommon("retry")}>
            {t("couldNotReach")}
          </InlineError>
        </div>
        {!frozen && <GrafanaLinksRow />}
      </div>
    );
  }
  if (!data) {
    return (
      <div className="space-y-4">
        <div className="p-8 text-center text-sm text-muted-foreground">
          {t("noData")}
        </div>
        {!frozen && <GrafanaLinksRow />}
      </div>
    );
  }

  if ("scope" in data) {
    return (
      <div className="space-y-4">
        {error && (
          <InlineError onRetry={() => void refetch()} retryLabel={tCommon("retry")}>
            {t("nodeStatusRefreshFailed")}
          </InlineError>
        )}
        <MachinesCard machines={data.nodes} />
        <p className="text-xs text-muted-foreground">{t("nodeStatusScope")}</p>
      </div>
    );
  }

  const issues = collectHealthIssues(data, t);

  return (
    <div className="space-y-4">
      <MachinesCard machines={data.cluster.machines} />
      {issues.length > 0 && <HealthIssuesList issues={issues} />}
      <div className={cn("flex-wrap items-center justify-between gap-3 pt-1 text-xs text-muted-foreground", FLEX)}>
        {issues.length === 0 ? (
          <span data-testid="status-all-healthy" className="inline-flex items-center gap-1.5">
            <span className="size-1.5 rounded-full bg-green-500" aria-hidden />
            {t("allServicesHealthy")}
          </span>
        ) : (
          <span />
        )}
        <GrafanaLinksRow />
      </div>
    </div>
  );
}

type StatusTone = "ok" | "warn" | "error" | "muted";

const TONE_TEXT: Record<StatusTone, string> = {
  ok: "text-green-600 dark:text-green-400",
  warn: "text-muted-foreground",
  error: "text-destructive",
  muted: "text-muted-foreground",
};

const TONE_DOT: Record<StatusTone, string> = {
  ok: "bg-green-500",
  warn: "bg-muted-foreground",
  error: "bg-destructive",
  muted: "bg-muted-foreground",
};

type MachineVerdictLabel =
  | "identityMismatch"
  | "statusUnknown"
  | "paused"
  | "online"
  | "stopped"
  | "offline";

function machineVerdict(m: MachineStatus): { label: MachineVerdictLabel; tone: StatusTone } {
  if (m.identity_mismatch) return { label: "identityMismatch", tone: "error" };
  if (m.online && m.paused === null) return { label: "statusUnknown", tone: "warn" };
  if (m.online && m.paused === true) return { label: "paused", tone: "warn" };
  if (m.online && m.paused === false) return { label: "online", tone: "ok" };
  if (m.stopped_at != null) return { label: "stopped", tone: "muted" };
  return { label: "offline", tone: "error" };
}

function StatusText({ m }: { m: MachineStatus }) {
  const t = useTranslations("insights.status");
  const v = machineVerdict(m);
  const codeDrift =
    m.running_sha != null && m.head_sha != null && m.running_sha !== m.head_sha;
  return (
    <span className={`inline-flex items-center gap-1.5 ${TONE_TEXT[v.tone]}`}>
      <span className={`size-1.5 rounded-full ${TONE_DOT[v.tone]}`} aria-hidden />
      {t(v.label)}
      {codeDrift && (
        <span
          className="text-muted-foreground"
          title={t("codeDrift", {
            running: m.running_sha?.slice(0, 7) ?? "?",
            head: m.head_sha?.slice(0, 7) ?? "?",
          })}
        >
          ⚠{m.running_sha?.slice(0, 7)}
        </span>
      )}
    </span>
  );
}

interface HealthIssue {
  key: string;
  name: string;
  detail: string;
}

function collectHealthIssues(
  data: SystemStatus,
  t: ReturnType<typeof useTranslations<"insights.status">>,
): HealthIssue[] {
  const issues: HealthIssue[] = [];
  for (const svc of data.services.items) {
    if (svc.online === false) {
      issues.push({
        key: `svc:${svc.name}`,
        name: svc.label,
        detail: svc.detail ?? t("serviceOffline"),
      });
    }
  }
  for (const m of data.cluster.machines) {
    if (!m.online) continue;
    if (m.serve_agent_runner && m.agent_host_online === false) {
      issues.push({
        key: `machine:${m.name}:agent-host`,
        name: m.name,
        detail: t("agentHostOffline"),
      });
    }
    if (m.supervisor_online === false) {
      issues.push({
        key: `machine:${m.name}:supervisor`,
        name: m.name,
        detail: t("supervisorOffline"),
      });
    }
  }
  return issues;
}

const NODE_STATE_LABELS = {
  responding: "nodeResponding",
  unavailable: "nodeProbeUnavailable",
  unverified: "nodeUnverified",
  degraded: "degraded",
} as const;

const NODE_SERVICE_LABELS = {
  entry_gateway: "nodeEntryGateway",
  archive_owner_peer: "nodeArchivePeer",
  local_agent_owner: "nodeAgentOwner",
  agent_owner_peer: "nodeAgentOwnerPeer",
} as const;

function NodeStatusText({ observation }: { observation: NodeStatusObservation }) {
  const t = useTranslations("insights.status");
  const tone = observation.state === "responding" ? "ok" : "muted";
  return (
    <div className="space-y-0.5">
      <span className={`inline-flex items-center gap-1.5 ${TONE_TEXT[tone]}`}>
        <span className={`size-1.5 rounded-full ${TONE_DOT[tone]}`} aria-hidden />
        {t(NODE_STATE_LABELS[observation.state])}
      </span>
      {observation.services.map(({ service, state }) => (
        <div key={service} className="text-muted-foreground">
          {t(NODE_SERVICE_LABELS[service])} · {t(NODE_STATE_LABELS[state])}
        </div>
      ))}
    </div>
  );
}

function MachinesCard({ machines }: { machines: readonly (MachineStatus | NodeStatusObservation)[] }) {
  const t = useTranslations("insights.status");
  const now = useWallDate();
  const frozen = useFrozenChat();

  if (machines.length === 0) {
    return (
      <p className="py-4 text-xs text-muted-foreground">
        {t(frozen ? "noData" : "noHostStarted")}
      </p>
    );
  }

  return (
    <div className={cn("rounded-md border border-border", OVERFLOW_HIDDEN)} data-testid="status-machines-card">
      <div className="border-b border-border px-3 py-2">
        <h3 className="text-sm font-semibold">{t("machines")}</h3>
      </div>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>{t("host")}</TableHead>
            <TableHead>{t("status")}</TableHead>
            <TableHead>{t("agents")}</TableHead>
            <TableHead>{t("upSince")}</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {machines.map((m) => "node" in m ? (
            <TableRow key={m.node}>
              <TableCell className="font-medium">{m.node}</TableCell>
              <TableCell className="text-xs"><NodeStatusText observation={m} /></TableCell>
              <TableCell className="tabular-nums text-xs">—</TableCell>
              <TableCell className="text-xs text-muted-foreground">—</TableCell>
            </TableRow>
          ) : (
            <TableRow key={m.name}>
              <TableCell className="font-medium">
                <span className="inline-flex flex-wrap items-center gap-1.5">
                  <span>{m.name}</span>
                  {m.serve_gateway && (
                    <span className="rounded-sm border border-border px-1.5 py-0.5 text-[10px] font-normal leading-none text-muted-foreground">
                      {t("gateway")}
                    </span>
                  )}
                  {m.is_staging && (
                    <span
                      className="rounded-sm border border-border px-1.5 py-0.5 text-[10px] font-normal leading-none text-muted-foreground"
                      title={t("stagingTitle")}
                    >
                      {t("staging")}
                    </span>
                  )}
                </span>
              </TableCell>
              <TableCell className="text-xs">
                <StatusText m={m} />
              </TableCell>
              <TableCell className="tabular-nums text-xs">
                {m.serve_agent_runner || m.agent_count > 0 ? m.agent_count : "—"}
              </TableCell>
              <TableCell className="text-xs text-muted-foreground">
                {m.online
                  ? formatRelative(m.up_since_at, now)
                  : m.stopped_at != null
                    ? t("stoppedAt", { time: formatRelative(m.stopped_at, now) })
                    : "—"}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </div>
  );
}

function HealthIssuesList({ issues }: { issues: HealthIssue[] }) {
  const t = useTranslations("insights.status");
  return (
    <div
      data-testid="status-health-issues"
      role="status"
      className="rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2.5 text-xs"
    >
      <div className={cn("items-center gap-1.5 font-medium text-destructive", FLEX)}>
        <AlertTriangle className="size-3.5 shrink-0" aria-hidden />
        <span>{t("serviceIssues")}</span>
      </div>
      <ul className="mt-1.5 space-y-1">
        {issues.map((issue) => (
          <li key={issue.key} className={cn("items-center justify-between gap-3 text-foreground", FLEX)}>
            <span className="font-medium">{issue.name}</span>
            <span className="font-mono text-muted-foreground">{issue.detail}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

function GrafanaLinksRow() {
  const t = useTranslations("insights.status");
  const linkClass =
    "inline-flex items-center gap-1 text-xs text-muted-foreground transition-colors hover:text-foreground";
  return (
    <div data-testid="status-grafana-links" className={cn("items-center gap-4", FLEX)}>
      <a href={OPS_DASHBOARD_URL} target="_blank" rel="noreferrer" className={linkClass}>
        {t("grafanaMetrics")}
        <ArrowUpRight className="size-3.5" aria-hidden />
      </a>
      <a href={GRAFANA_FIRING_ALERTS_URL} target="_blank" rel="noreferrer" className={linkClass}>
        {t("grafanaAlerts")}
        <ArrowUpRight className="size-3.5" aria-hidden />
      </a>
    </div>
  );
}
