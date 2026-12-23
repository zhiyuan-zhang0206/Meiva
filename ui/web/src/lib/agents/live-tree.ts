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

type Ordered = Pick<LiveConversationLink, "agent" | "alias">;

/** Highest alias first. Agents without one follow, newest first: a UUIDv7 starts with its birth
 *  time. An alias is a canonical decimal string that may exceed a safe integer, so the longer one
 *  is the higher one. */
export function compareByAlias(a: Ordered, b: Ordered): number {
  const left = a.alias ?? "";
  const right = b.alias ?? "";
  if (left.length !== right.length) return right.length - left.length;
  if (left !== right) return left > right ? -1 : 1;
  if (a.agent === b.agent) return 0;
  return a.agent > b.agent ? -1 : 1;
}

export function visibleAgentTree(agents: readonly LiveConversationLink[]) {
  const byAgent = new Map(agents.map((link) => [link.agent, link]));
  const nodes = new Map<AgentUuid, LiveNode>();
  for (const link of agents.toSorted(compareByAlias)) {
    if (!link.chat_view?.hidden) {
      nodes.set(link.agent, { link, children: [] });
    }
  }

  const above = new Map<AgentUuid, AgentUuid>();
  for (const { link } of nodes.values()) {
    let parent = link.parent?.agent;
    const seen = new Set([link.agent]);
    while (parent && !nodes.has(parent) && !seen.has(parent)) {
      seen.add(parent);
      parent = byAgent.get(parent)?.parent?.agent;
    }
    if (parent && !seen.has(parent)) above.set(link.agent, parent);
  }

  const roots: LiveNode[] = [];
  for (const node of nodes.values()) {
    const parent = above.get(node.link.agent);
    const parentNode = parent && !leadsBack(node.link.agent, above) ? nodes.get(parent) : undefined;
    (parentNode?.children ?? roots).push(node);
  }
  return { nodes, roots };
}

/** Whether the Agents above `agent` come round to it. The Hosts answer without cycles; rows kept
 *  from a silent Host or a nesting not yet answered could still close one, and its members
 *  would then hang under each other and be drawn nowhere. */
function leadsBack(agent: AgentUuid, above: ReadonlyMap<AgentUuid, AgentUuid>): boolean {
  const seen = new Set<AgentUuid>();
  let current = above.get(agent);
  while (current && !seen.has(current)) {
    if (current === agent) return true;
    seen.add(current);
    current = above.get(current);
  }
  return false;
}

/** The visible Agents `agent` may be nested under: all but itself and those below it. */
export function nestTargets(
  agent: AgentUuid,
  agents: readonly LiveConversationLink[],
): LiveConversationLink[] {
  const { nodes } = visibleAgentTree(agents);
  const below = new Set<AgentUuid>([agent]);
  const pending = [...(nodes.get(agent)?.children ?? [])];
  for (let node = pending.pop(); node; node = pending.pop()) {
    below.add(node.link.agent);
    pending.push(...node.children);
  }
  return [...nodes.values()].map((node) => node.link).filter((link) => !below.has(link.agent));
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
): DockDescendant[] {
  const tree = visibleAgentTree(roster);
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
