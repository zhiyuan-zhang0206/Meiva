"use client";

import * as Popover from "@radix-ui/react-popover";
import { Fragment } from "react";

import { descendantName, flattenDescendants, type DescendantNode } from "@/lib/agents/descendants";
import type { AgentUuid } from "@/lib/contracts/types";
import { useWallDate } from "@/lib/format/now/use-wall-date";
import { formatRelative } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { harnessDisplayName } from "@/lib/harness/harness";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import { STATUS_WORKING, harnessSessionScope } from "@/lib/shared-copy";
import type { InspectorActivitySection } from "@/lib/state/store";

import { AgentHoverContent, AgentHoverGroup, AgentModelDetails, LIVE_LIVENESS_LABELS, useAgentRowHover } from "./agent-hover-card";
import { AgentRowPill, AgentRowWorkingSlot } from "./agent-row";
import { AGENT_ACTIVITIES, RowActivity } from "./row-activity";

interface RowHandlers {
  readonly onSelect?: (agent: AgentUuid) => void;
  readonly onInspect?: (agent: AgentUuid, section: InspectorActivitySection) => void;
}

/** The descendants of one Agent as a tree, the same rows at every depth. `total` counts every
 *  active descendant; those the Host did not list are summed in a last row. */
export function DescendantTree({ nodes, total, ...handlers }: RowHandlers & {
  nodes: readonly DescendantNode[];
  total: number;
}) {
  const unlisted = total - flattenDescendants(nodes).length;
  return (
    <AgentHoverGroup>
      <ul data-testid="descendant-tree">
        {nodes.map((node) => <DescendantRow key={node.key} node={node} depth={0} {...handlers} />)}
        {unlisted > 0 && (
          <li className="px-1.5 py-1 text-xs text-muted-foreground">{`${unlisted} more`}</li>
        )}
      </ul>
    </AgentHoverGroup>
  );
}

function DescendantRow({ node, depth, onSelect, onInspect }: RowHandlers & {
  node: DescendantNode;
  depth: number;
}) {
  const { hoverOpen, onMouseEnter, onMouseLeave, dismissHover } = useAgentRowHover(node.key, false);
  const { agent } = node;
  const name = (
    <>
      {descendantName(node)}
      {node.working && <span className="sr-only">{` ${STATUS_WORKING}`}</span>}
    </>
  );
  const nameClass = cn(MIN_W_0, FLEX_1, "truncate py-1 text-left");
  return (
    <li className="agent-row-item">
      <Popover.Root open={hoverOpen}>
        <Popover.Anchor asChild>
          <div className="relative">
            <AgentRowPill depth={depth} active={false}>
              {agent && onSelect ? (
                <button
                  type="button"
                  className={cn(nameClass, "cursor-pointer rounded-sm hover:bg-accent/60")}
                  onMouseEnter={onMouseEnter}
                  onMouseLeave={onMouseLeave}
                  onClick={() => {
                    dismissHover();
                    onSelect(agent);
                  }}
                >
                  {name}
                </button>
              ) : (
                <span
                  className={cn(nameClass, "cursor-default")}
                  onMouseEnter={onMouseEnter}
                  onMouseLeave={onMouseLeave}
                >
                  {name}
                </span>
              )}
              <RowActivity
                agent={{
                  active_shells_count: node.shellsCount,
                  active_schedules_count: node.schedulesCount,
                  active_descendants_count: node.descendantsCount,
                  has_live_background: node.hasLiveBackground,
                }}
                schedules={node.schedules}
                onInspect={agent && onInspect ? (section) => onInspect(agent, section) : undefined}
              />
              <AgentRowWorkingSlot working={node.working} />
            </AgentRowPill>
          </div>
        </Popover.Anchor>
        {hoverOpen && <DescendantHoverCard node={node} />}
      </Popover.Root>
      {node.children.length > 0 && (
        <ul>
          {node.children.map((child) => (
            <DescendantRow
              key={child.key}
              node={child}
              depth={depth + 1}
              onSelect={onSelect}
              onInspect={onInspect}
            />
          ))}
        </ul>
      )}
    </li>
  );
}

function DescendantHoverCard({ node }: { node: DescendantNode }) {
  const now = useWallDate();
  const harness = node.harness ? harnessDisplayName(node.harness) : null;
  // A harness's own sub-agent is named by its harness: it has no conversation here.
  const scope = node.agent || !harness ? harness : harnessSessionScope(harness);
  const facts = [
    node.liveness ? LIVE_LIVENESS_LABELS[node.liveness] : null,
    scope,
    node.node,
  ].filter((fact) => Boolean(fact));
  return (
    <AgentHoverContent testId="descendant-hover-card">
      <p className="font-mono text-xs font-semibold leading-snug break-words">{descendantName(node)}</p>
      <div className="mt-1.5 space-y-1 text-[11px]">
        <p className={cn("items-center gap-1.5 text-muted-foreground", MIN_W_0, FLEX)}>
          {facts.map((fact, index) => (
            <Fragment key={index}>
              {index > 0 && <span aria-hidden>{"·"}</span>}
              <span className="truncate">{fact}</span>
            </Fragment>
          ))}
        </p>
        {node.lastActiveAt && (
          <p className="tabular-nums text-muted-foreground">
            <time dateTime={node.lastActiveAt}>{`Active ${formatRelative(node.lastActiveAt, now)}`}</time>
          </p>
        )}
        {node.schedulesCount > 0 && (
          <p className="text-muted-foreground">{AGENT_ACTIVITIES.schedules.label(node.schedulesCount)}</p>
        )}
        {node.unread && <p className="text-muted-foreground">{"Unread message"}</p>}
        <AgentModelDetails model={node.model} effort={node.effort} />
      </div>
    </AgentHoverContent>
  );
}
