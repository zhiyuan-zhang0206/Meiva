import {
  agentLivenessState,
  isAgentUuid,
  isAgentWorking,
  type AgentLivenessState,
  type AgentUuid,
  type LiveConversationLink,
  type LiveDescendant,
  type LiveSchedule,
  type LiveShell,
} from "../contracts/types";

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
  /** What it started itself; the lists may be shorter than the counts. */
  readonly shellsCount: number;
  readonly schedulesCount: number;
  readonly descendantsCount: number;
  /** Background work of its own that it cannot list. */
  readonly hasLiveBackground?: boolean;
  readonly shells: readonly LiveShell[];
  readonly schedules: readonly LiveSchedule[];
  readonly children: readonly DescendantNode[];
}

/** The host's projection contains one entry for each unshown active descendant. */
export function unshownDescendantCount(listed: readonly LiveDescendant[] | undefined): number {
  return listed?.length ?? 0;
}

/** Hang the Agent's unshown active descendants by parent_id. */
export function descendantTree(
  listed: readonly LiveDescendant[],
  roster: readonly LiveConversationLink[],
): DescendantNode[] {
  const byAgent = new Map(roster.map((entry) => [entry.agent, entry]));
  const identity = (item: LiveDescendant) => item.agent ?? item.external_id ?? "";
  const known = new Set(listed.map(identity));
  const below = new Map<string, LiveDescendant[]>();
  for (const item of listed) {
    const above = item.parent_id != null && known.has(item.parent_id) ? item.parent_id : "";
    const siblings = below.get(above);
    if (siblings) siblings.push(item);
    else below.set(above, [item]);
  }
  const build = (above: string): DescendantNode[] =>
    (below.get(above) ?? []).map((item) => {
      const agent = isAgentUuid(item.agent) ? item.agent : undefined;
      const link = agent ? byAgent.get(agent) : undefined;
      const alias = link?.alias ?? item.alias;
      const children = build(identity(item));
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
        descendantsCount: children.reduce((count, child) => count + 1 + child.descendantsCount, 0),
        hasLiveBackground: item.has_live_background ?? undefined,
        shells: item.shells ?? [],
        schedules: item.active_schedules ?? [],
        children,
      };
    });
  return build("");
}

/** How a row is named where it stands alone. */
export function descendantName(node: DescendantNode): string {
  return [node.alias == null ? null : `#${node.alias}`, node.label].filter(Boolean).join(" · ");
}
