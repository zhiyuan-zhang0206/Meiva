import {
  agentLivenessState,
  isAgentActive,
  isAgentUuid,
  isAgentWorking,
  type AgentLivenessState,
  type AgentUuid,
  type LiveConversationLink,
  type LiveDescendant,
  type LiveSchedule,
  type LiveShell,
} from "../contracts/types";
import { visibleAgentTree, type LiveNode } from "./live-tree";

export interface DescendantNode {
  readonly key: string;
  readonly agent?: AgentUuid;
  readonly alias?: string | null;
  readonly label: string;
  readonly working: boolean;
  readonly liveness?: AgentLivenessState;
  readonly node?: string;
  readonly harness?: string;
  readonly model?: string | null;
  readonly effort?: string | null;
  readonly unread?: boolean;
  readonly lastActiveAt?: string | null;
  /** Its own and its hidden descendants'. */
  readonly shellsCount: number;
  readonly schedulesCount: number;
  readonly descendantsCount: number;
  /** Background work of its own that it cannot list. */
  readonly hasLiveBackground?: boolean;
  /** What it started itself. */
  readonly shells: readonly LiveShell[];
  readonly schedules: readonly LiveSchedule[];
  readonly children: readonly DescendantNode[];
}

function rosterNode(link: LiveConversationLink, children: readonly DescendantNode[]): DescendantNode {
  return {
    key: link.agent,
    agent: link.agent,
    alias: link.alias,
    label: link.label ?? (link.alias == null ? link.agent : ""),
    working: isAgentWorking(link),
    liveness: agentLivenessState(link),
    node: link.node,
    harness: link.harness,
    model: link.llm_model,
    effort: link.reasoning_effort,
    unread: link.chat_view?.unread,
    lastActiveAt: link.last_active_at,
    shellsCount: link.active_shells_count ?? 0,
    schedulesCount: link.active_schedules_count ?? link.active_schedules?.length ?? 0,
    descendantsCount: link.active_hidden_descendants_count ?? 0,
    shells: link.shells ?? [],
    schedules: link.active_schedules ?? [],
    children,
  };
}

/** The rows of `listed`, hung by `parent_id`; one whose parent is not listed hangs at the top. */
function listedTree(
  listed: readonly LiveDescendant[],
  roster: ReadonlyMap<AgentUuid, LiveConversationLink>,
): DescendantNode[] {
  const identity = (item: LiveDescendant) => item.agent ?? item.external_id ?? "";
  const known = new Set(listed.map(identity));
  const below = new Map<string, LiveDescendant[]>();
  for (const item of listed) {
    const above = item.parent_id != null && known.has(item.parent_id) ? item.parent_id : "";
    below.set(above, [...(below.get(above) ?? []), item]);
  }
  const build = (above: string): DescendantNode[] =>
    (below.get(above) ?? []).map((item) => {
      const agent = isAgentUuid(item.agent) ? item.agent : undefined;
      const link = agent ? roster.get(agent) : undefined;
      const alias = link?.alias ?? item.alias;
      return {
        key: identity(item),
        agent,
        alias,
        label: link?.label ?? item.label ?? (alias == null ? (agent ?? "(unnamed)") : ""),
        working: isAgentWorking(item),
        liveness: agentLivenessState(item),
        node: item.node,
        harness: item.harness,
        model: link?.llm_model ?? item.model,
        effort: link?.reasoning_effort,
        unread: link?.chat_view?.unread,
        lastActiveAt: item.last_active_at ?? item.started_at,
        shellsCount: item.active_shells_count,
        schedulesCount: item.active_schedules_count,
        descendantsCount: item.active_descendants_count ?? 0,
        hasLiveBackground: item.has_live_background ?? undefined,
        shells: item.shells ?? [],
        schedules: item.active_schedules ?? [],
        children: build(identity(item)),
      };
    });
  return build("");
}

/** Everything active below `agent`: the Agents with a row of their own as the sidebar nests them,
 *  each above what its row lists. `listed` is what `agent`'s own row lists. */
export function descendantTree(
  agent: AgentUuid | undefined,
  roster: readonly LiveConversationLink[],
  listed: readonly LiveDescendant[] | undefined,
): DescendantNode[] {
  const byAgent = new Map(roster.map((entry) => [entry.agent, entry]));
  const visible = (nodes: readonly LiveNode[]): DescendantNode[] =>
    nodes
      .filter((node) => isAgentActive(node.link))
      .map((node) =>
        rosterNode(node.link, [
          ...visible(node.children),
          ...listedTree(node.link.descendants ?? [], byAgent),
        ]),
      );
  return [
    ...visible((agent ? visibleAgentTree(roster).nodes.get(agent)?.children : undefined) ?? []),
    ...listedTree(listed ?? [], byAgent),
  ];
}

/** Every row of the tree, parents first. */
export function flattenDescendants(nodes: readonly DescendantNode[]): DescendantNode[] {
  return nodes.flatMap((node) => [node, ...flattenDescendants(node.children)]);
}

/** How a row is named where it stands alone. */
export function descendantName(node: DescendantNode): string {
  return [node.alias == null ? null : `#${node.alias}`, node.label].filter(Boolean).join(" · ");
}

/** What each descendant started, for a list grouped by who started it. */
export function ownedBy<Item>(
  nodes: readonly DescendantNode[],
  pick: (node: DescendantNode) => readonly Item[],
): { owner: DescendantNode; items: readonly Item[] }[] {
  return flattenDescendants(nodes)
    .map((owner) => ({ owner, items: pick(owner) }))
    .filter(({ items }) => items.length > 0);
}
