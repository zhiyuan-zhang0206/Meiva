"use client";

import { SquareTerminal } from "lucide-react";
import { useTranslations } from "next-intl";
import { useMemo } from "react";

import { AgentHoverGroup, AgentRowPill, AgentRowWorkingSlot } from "@/components/agents/agent-row";
import { LiveAgentTree, visibleAgentTree } from "@/components/agent-sidebar/live-tree";
import { activeLiveSubagents, AGENT_ACTIVITIES, RowActivity } from "@/components/agents/row-activity";
import { Section } from "@/components/inspector/inspector-section";
import { WorkingRing } from "@/components/ui/working-ring";
import { isAgentUuid, liveConversationAddress, type AgentUuid, type LiveConversationLink, type LiveShell, type LiveSubagent } from "@/lib/contracts/types";
import { useNow } from "@/lib/format/now/use-now";
import { useWallDate } from "@/lib/format/now/use-wall-date";
import { formatRelative, formatUptime } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { harnessDisplayName } from "@/lib/harness/harness";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import { useStore, type InspectorActivitySection } from "@/lib/state/store";
import { useLiveChatView, useWallNow } from "@/lib/transport/transport-context";

export function SubagentsSection({ workers: liveWorkers, onInspectActivity }: {
  workers?: readonly LiveSubagent[];
  onInspectActivity?: (agent: AgentUuid, section: InspectorActivitySection) => void;
}) {
  const t = useTranslations("inspector");
  const liveChat = useLiveChatView();
  const activeId = useStore((state) => state.activeId);
  const showHidden = useStore((state) => state.showHiddenLiveAgents);
  const continuation = liveChat?.continuation;
  const roster = liveChat?.agents;
  const tree = useMemo(() => visibleAgentTree(roster ?? [], showHidden), [roster, showHidden]);
  const selectedAgent = isAgentUuid(activeId) ? activeId :
    continuation?.address === activeId ? continuation.agent :
      roster?.find((agent) => liveConversationAddress(agent) === activeId)?.agent;
  const children = selectedAgent ? tree.nodes.get(selectedAgent)?.children ?? [] : [];
  const workers = activeLiveSubagents(liveWorkers)
    .filter((worker) => !isAgentUuid(worker.agent) || !children.some(({ link }) => link.agent === worker.agent))
    .toSorted((a, b) => Number(b.status === "running") - Number(a.status === "running"));
  if (!workers.length && !children.length) return null;

  const rosterByAgent = new Map(roster?.map((agent) => [agent.agent, agent]));
  const { Icon, section, title } = AGENT_ACTIVITIES.subagents;
  function select(agent: AgentUuid) {
    const { setActiveId, setMobileSidebarOpen } = useStore.getState();
    setActiveId(agent);
    setMobileSidebarOpen(false);
  }

  function inspect(_: unknown, uuid: AgentUuid, target: InspectorActivitySection) {
    select(uuid);
    onInspectActivity?.(uuid, target);
  }

  return (
    <Section icon={<Icon className="size-3" aria-hidden />} title={t(title)} focusTarget={section} badge={String(workers.length + children.length)}>
      <AgentHoverGroup>
        <ul>
          <LiveAgentTree rows={children} active={selectedAgent ?? null} onSelect={(_, uuid) => select(uuid)} onInspectActivity={inspect} />
          {workers.map((worker, index) => {
            if (!isAgentUuid(worker.agent)) {
              return <ObservedSession key={worker.external_id ?? index} worker={worker} />;
            }
            const known = rosterByAgent.get(worker.agent);
            const agent: LiveConversationLink = {
              agent: worker.agent,
              alias: known?.alias ?? worker.alias,
              label: known?.label ?? worker.label,
              status: worker.status,
              harness: worker.harness,
              node: worker.node,
              llm_model: known?.llm_model ?? worker.model ?? undefined,
              reasoning_effort: known?.reasoning_effort,
              last_seen_at: worker.last_active_at ?? known?.last_seen_at,
              chat_view: known?.chat_view,
              capabilities: known?.capabilities,
              active_shells_count: worker.active_shells_count,
              active_workers_count: worker.active_workers_count,
              active_schedules: known?.active_schedules,
            };
            return (
              <LiveAgentTree
                key={agent.agent}
                rows={[{ link: agent, children: [] }]}
                hoverDetails={
                  <SubagentHoverDetails
                    startedAt={agent.last_seen_at ? null : worker.started_at}
                    schedules={agent.active_schedules?.length ? 0 : worker.active_schedules_count}
                  />
                }
                active={selectedAgent ?? null}
                onSelect={(_, uuid) => select(uuid)}
                onInspectActivity={inspect}
              />
            );
          })}
        </ul>
      </AgentHoverGroup>
    </Section>
  );
}

function SubagentHoverDetails({ startedAt, schedules }: {
  startedAt?: string | null;
  schedules: number;
}) {
  const t = useTranslations("agentRow");
  const now = useWallDate();
  return (
    <>
      {startedAt && (
        <time dateTime={startedAt} className="block tabular-nums text-muted-foreground">
          {formatRelative(startedAt, now)}
        </time>
      )}
      {schedules > 0 && (
        <p className="text-muted-foreground">{t("activeSchedules", { count: schedules })}</p>
      )}
    </>
  );
}

function ObservedSession({ worker }: { worker: LiveSubagent }) {
  const t = useTranslations("inspector");
  const rowText = useTranslations("agentRow");
  const now = useNow(1_000, useWallNow());
  const name = worker.label ?? t("unnamed");
  const scope = t("harnessSessionScope", { harness: harnessDisplayName(worker.harness) });
  const timestamp = worker.last_active_at ?? worker.started_at;
  const working = worker.status === "running";
  return (
    <li className="agent-row-item">
      <AgentRowPill depth={0} active={false}>
        <span className={cn(MIN_W_0, FLEX_1)} title={`${name} · ${scope}`}>
          <span className="block truncate">{name}</span>
          <span className="block truncate text-[10.5px] text-muted-foreground">{scope}</span>
          {working && <span className="sr-only">{rowText("statusWorking")}</span>}
        </span>
        <RowActivity agent={worker} />
        {timestamp && (
          <time dateTime={timestamp} title={timestamp} className="ml-1 shrink-0 text-[10.5px] text-muted-foreground">
            {formatRelative(timestamp, now)}
          </time>
        )}
        <AgentRowWorkingSlot working={working} />
      </AgentRowPill>
    </li>
  );
}

export function ShellsSection({ shells }: { shells?: readonly LiveShell[] }) {
  const t = useTranslations("inspector");
  if (!shells?.length) return null;
  const { Icon, section, title } = AGENT_ACTIVITIES.shells;
  return (
    <Section icon={<Icon className="size-3" aria-hidden />} title={t(title)} focusTarget={section} badge={String(shells.length)}>
      <ul className="space-y-1">
        {shells.map((task) => <BackgroundTaskRow key={task.task_id} task={task} />)}
      </ul>
    </Section>
  );
}

function BackgroundTaskRow({ task }: { task: LiveShell }) {
  const t = useTranslations("inspector");
  const now = useNow(1_000, useWallNow());
  const openedAt = task.started_at ? Date.parse(task.started_at) : NaN;
  const duration = Number.isFinite(openedAt)
    ? Math.max(0, Math.floor((now.getTime() - openedAt) / 1000))
    : task.uptime_seconds;
  const isHarness = task.source === "harness";
  const kind = t("taskShell");
  const shellSessionId = isHarness ? null : (task.shell_session_id ?? null);
  const harnessName = task.harness ? harnessDisplayName(task.harness) : t("sourceHarness");
  const subtitle = isHarness
    ? `${kind} · ${harnessName}`
    : `${kind}${shellSessionId != null ? ` · #${shellSessionId}` : ""}`;
  const tooltip = isHarness
    ? `${task.label ?? t("unnamed")} · ${t("harnessSessionScope", { harness: harnessName })}`
    : undefined;
  return (
    <li className="rounded-md border border-border bg-sidebar-accent/40">
      <div className={cn(FLEX, "items-center")}>
        <div className={cn(FLEX, MIN_W_0, "w-full items-center gap-2 rounded px-2.5 py-2 text-left")} title={tooltip}>
          <SquareTerminal className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
          <span className={cn(MIN_W_0, FLEX_1)}>
            <span className="block break-words text-xs font-medium">
              {task.label ?? t("unnamed")}
            </span>
            <span className="block text-[10.5px] text-muted-foreground">
              {subtitle}
            </span>
          </span>
          <span className="shrink-0 text-right text-[10.5px] text-muted-foreground">
            <span className={cn(FLEX, "items-center justify-end gap-1")}>
              <WorkingRing className="size-3" />
              {t("taskRunning")}
            </span>
            {duration != null && <span className="font-mono tabular-nums">{formatUptime(duration)}</span>}
          </span>
        </div>
      </div>
    </li>
  );
}
