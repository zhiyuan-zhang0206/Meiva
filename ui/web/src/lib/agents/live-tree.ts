import {
  agentLivenessState,
  isAgentActive,
  isAgentUuid,
  isAgentWorking,
  type AgentLivenessState,
  type AgentUuid,
  type LiveConversationLink,
  type LiveSubagent,
} from "../contracts/types";

export interface LiveNode {
  readonly link: LiveConversationLink;
  readonly children: LiveNode[];
}

export function compareLiveAliases(a: { alias?: string | null }, b: { alias?: string | null }): number {
  if (a.alias == null) return b.alias == null ? 0 : 1;
  if (b.alias == null) return -1;
  return b.alias.length - a.alias.length || (a.alias === b.alias ? 0 : a.alias > b.alias ? -1 : 1);
}

export function visibleAgentTree(agents: readonly LiveConversationLink[], showHidden: boolean) {
  const byAgent = new Map(agents.map((link) => [link.agent, link]));
  const nodes = new Map<AgentUuid, LiveNode>();
  for (const link of agents.toSorted(compareLiveAliases)) {
    if (showHidden || !link.chat_view?.hidden) {
      nodes.set(link.agent, { link, children: [] });
    }
  }

  const roots: LiveNode[] = [];
  for (const node of nodes.values()) {
    let parent = node.link.parent?.agent;
    const seen = new Set([node.link.agent]);
    while (parent && !nodes.has(parent) && !seen.has(parent)) {
      seen.add(parent);
      parent = byAgent.get(parent)?.parent?.agent;
    }
    const parentNode = parent && !seen.has(parent) ? nodes.get(parent) : undefined;
    (parentNode?.children ?? roots).push(node);
  }
  return { nodes, roots };
}

export function isSubagentActive(worker: LiveSubagent): boolean {
  if (worker.active != null) return worker.active;
  if (worker.liveness != null) return worker.liveness === "working" || worker.liveness === "active";
  return (
    isAgentWorking(worker) ||
    Boolean(worker.has_live_schedule) ||
    Boolean(worker.has_live_background) ||
    worker.active_shells_count > 0 ||
    worker.active_schedules_count > 0 ||
    (worker.active_descendants_count ?? 0) > 0 ||
    worker.active_workers_count > 0
  );
}

export function activeLiveSubagents(workers: readonly LiveSubagent[] | undefined): LiveSubagent[] {
  if (!workers) return [];
  return workers.filter((worker) => !worker.display_to_user && isSubagentActive(worker));
}

export interface DockDescendant {
  readonly key: string;
  readonly agent?: AgentUuid;
  readonly alias?: string | null;
  readonly label: string;
  readonly working: boolean;
  readonly liveness?: AgentLivenessState;
  readonly node?: string;
  readonly harness?: string;
}

function collectActiveTreeLinks(nodes: readonly LiveNode[], out: LiveConversationLink[]): void {
  for (const node of nodes) {
    if (isAgentActive(node.link)) {
      out.push(node.link);
      collectActiveTreeLinks(node.children, out);
    }
  }
}

export function collectActiveDescendants(
  agent: AgentUuid,
  roster: readonly LiveConversationLink[],
  liveWorkers: readonly LiveSubagent[] | undefined,
  showHidden: boolean,
): DockDescendant[] {
  const tree = visibleAgentTree(roster, showHidden);
  const treeLinks: LiveConversationLink[] = [];
  collectActiveTreeLinks(tree.nodes.get(agent)?.children ?? [], treeLinks);
  const seen = new Set<AgentUuid>(treeLinks.map((link) => link.agent));
  const rosterByAgent = new Map(roster.map((entry) => [entry.agent, entry]));
  const items: DockDescendant[] = treeLinks.map((link) => ({
    key: link.agent,
    agent: link.agent,
    alias: link.alias,
    label: link.label ?? (link.alias == null ? link.agent : ""),
    working: isAgentWorking(link),
    liveness: agentLivenessState(link),
    node: link.node,
    harness: link.harness,
  }));
  const workers = activeLiveSubagents(liveWorkers)
    .filter((worker) => !isAgentUuid(worker.agent) || !seen.has(worker.agent))
    .toSorted((a, b) => Number(isAgentWorking(b)) - Number(isAgentWorking(a)));
  for (const [index, worker] of workers.entries()) {
    if (!isAgentUuid(worker.agent)) {
      items.push({
        key: worker.external_id ?? `harness:${index}:${worker.label ?? ""}`,
        label: worker.label ?? "(unnamed)",
        working: isAgentWorking(worker),
        liveness: agentLivenessState(worker),
        node: worker.node,
        harness: worker.harness,
      });
      continue;
    }
    const known = rosterByAgent.get(worker.agent);
    const alias = known?.alias ?? worker.alias;
    const label = known?.label ?? worker.label ?? (alias == null ? worker.agent : "");
    items.push({
      key: worker.agent,
      agent: worker.agent,
      alias,
      label,
      working: isAgentWorking(worker) || Boolean(known?.working),
      liveness: worker.liveness ?? known?.liveness,
      node: worker.node,
      harness: worker.harness,
    });
  }
  return items;
}
