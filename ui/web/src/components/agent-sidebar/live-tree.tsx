"use client";

import { ChevronRight, ScanSearch } from "lucide-react";
import { useTranslations } from "next-intl";
import { useMemo, useState } from "react";

import { TreeGuides } from "@/components/agents/agent-row";
import {
  liveConversationAddress,
  liveConversationLabel,
  type ConversationAddress,
  type LiveConversationLink,
} from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";

interface LiveNode {
  readonly key: string;
  readonly alias?: string | null;
  readonly label?: string | null;
  readonly link?: LiveConversationLink;
  readonly children: LiveNode[];
}

export function compareLiveAliases(a: { alias?: string | null }, b: { alias?: string | null }): number {
  if (a.alias == null) return b.alias == null ? 0 : 1;
  if (b.alias == null) return -1;
  return b.alias.length - a.alias.length || (a.alias === b.alias ? 0 : a.alias > b.alias ? -1 : 1);
}

function visibleTree(agents: readonly LiveConversationLink[]): LiveNode[] {
  const nodes = new Map<string, LiveNode>();
  const parents = new Map<string, string>();
  for (const link of agents) {
    const key = link.alias ?? link.agent;
    nodes.set(key, { key, alias: link.alias, link, children: [] });
    if (link.parent_alias != null) parents.set(key, link.parent_alias);
  }
  for (const link of agents) {
    for (const [position, ancestor] of (link.ancestors ?? []).entries()) {
      if (!nodes.has(ancestor.alias)) {
        nodes.set(ancestor.alias, { key: ancestor.alias, ...ancestor, children: [] });
      }
      const parent = link.ancestors?.[position + 1];
      if (parent && !nodes.get(ancestor.alias)?.link && !parents.has(ancestor.alias)) {
        parents.set(ancestor.alias, parent.alias);
      }
    }
  }
  const roots: LiveNode[] = [];
  for (const node of [...nodes.values()].sort(compareLiveAliases)) {
    const parent = parents.get(node.key);
    const visited = new Set([node.key]);
    let cursor = parent;
    while (cursor !== undefined && !visited.has(cursor) && visited.size <= 32) {
      visited.add(cursor);
      cursor = parents.get(cursor);
    }
    const parentNode = cursor === undefined && parent !== undefined ? nodes.get(parent) : undefined;
    (parentNode?.children ?? roots).push(node);
  }
  return roots;
}

interface TreeActions {
  active: ConversationAddress | null;
  onSelect: (address: ConversationAddress) => void;
  onInspect?: (address: ConversationAddress) => void;
}

export function LiveAgentTree({ agents, ...actions }: TreeActions & { agents: readonly LiveConversationLink[] }) {
  const tree = useMemo(() => visibleTree(agents), [agents]);
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(() => new Set());
  const toggle = (key: string) => setCollapsed((previous) => {
    const next = new Set(previous);
    if (!next.delete(key)) next.add(key);
    return next;
  });

  const render = (node: LiveNode, depth: number) => (
    <LiveSidebarRow
      key={node.key}
      node={node}
      depth={depth}
      expanded={!collapsed.has(node.key)}
      onToggle={() => toggle(node.key)}
      renderChild={render}
      {...actions}
    />
  );
  return tree.map((node) => render(node, 0));
}

function LiveSidebarRow({ node, depth, expanded, onToggle, renderChild, active, onSelect, onInspect }: TreeActions & {
  node: LiveNode;
  depth: number;
  expanded: boolean;
  onToggle: () => void;
  renderChild: (node: LiveNode, depth: number) => React.ReactNode;
}) {
  const t = useTranslations("inspector");
  const sidebar = useTranslations("sidebar");
  const link = node.link;
  const address = link === undefined ? null : liveConversationAddress(link);
  const selected = link !== undefined && (active === address || active === link.agent);
  const label = link ? liveConversationLabel(link) : node.label ? `#${node.alias} · ${node.label}` : `#${node.alias}`;
  const rowClass = cn(MIN_W_0, FLEX_1, "min-h-5 truncate text-left pointer-coarse:min-h-6");
  return (
    <li data-live-agent-alias={node.alias ?? undefined}>
      <div className="agent-row-item group relative">
        <TreeGuides depth={depth} />
        <div
          className={cn(
            FLEX, "agent-row-pill w-full items-center pr-2 font-mono text-xs leading-4",
            selected && "agent-row-pill-active bg-sidebar-accent text-sidebar-accent-foreground",
          )}
          style={{ paddingLeft: 10 + depth * 12 }}
        >
          {node.children.length > 0 ? (
            <button
              type="button"
              aria-label={sidebar(expanded ? "collapseAgentBranch" : "expandAgentBranch", { agent: label })}
              aria-expanded={expanded}
              onClick={onToggle}
              className="mr-1 grid size-5 shrink-0 place-items-center rounded hover:bg-sidebar-accent pointer-coarse:size-6"
            >
              <ChevronRight aria-hidden className={cn("size-3", expanded && "rotate-90")} />
            </button>
          ) : <span aria-hidden className="mr-1 size-5 shrink-0 pointer-coarse:size-6" />}
          {address === null ? <span className={rowClass}>{label}</span> : (
            <button
              type="button"
              aria-current={selected ? "true" : undefined}
              onClick={() => onSelect(address)}
              className={cn(rowClass, "cursor-default")}
            >
              {label}
            </button>
          )}
          {address !== null && onInspect && (
            <button
              type="button"
              aria-label={t("openAgentInspector", { agent: label })}
              onClick={() => onInspect(address)}
              className="ml-1 grid size-5 shrink-0 place-items-center rounded text-muted-foreground hover:bg-sidebar-accent hover:text-foreground pointer-coarse:size-6"
            >
              <ScanSearch aria-hidden className="size-3" />
            </button>
          )}
        </div>
      </div>
      {expanded && node.children.length > 0 && <ul>{node.children.map((child) => renderChild(child, depth + 1))}</ul>}
    </li>
  );
}
