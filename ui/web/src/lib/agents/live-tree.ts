import {
  type AgentUuid,
  type LiveConversationLink,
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

/** One row of the tree below an Agent: another Meiva Agent, or a harness's own sub-agent,
 *  which has no conversation to open. */
