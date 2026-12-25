"use client";

import * as Popover from "@radix-ui/react-popover";
import { Fragment } from "react";

import { descendantName, flattenDescendants, type DescendantNode } from "@/lib/agents/descendants";
import type { AgentUuid } from "@/lib/contracts/types";
import { useWallDate } from "@/lib/format/now/use-wall-date";
import { formatRelative } from "@/lib/format/time";
import { cn } from "@/lib/format/utils";
import { harnessDisplayName } from "@/lib/harness/harness";
import { FLEX, MIN_W_0 } from "@/lib/layout/layout";
import { STATUS_WORKING, harnessSessionScope } from "@/lib/shared-copy";
import type { ActivitySection } from "@/lib/state/store";

import { AgentHoverContent, AgentHoverGroup, AgentModelDetails, LIVE_LIVENESS_LABELS, useAgentRowHover } from "./agent-hover-card";
import { AgentRow, AgentRowName } from "./agent-row";
import { AGENT_ACTIVITIES, RowActivity } from "./row-activity";

interface RowHandlers {
  readonly onSelect?: (agent: AgentUuid) => void;
  readonly onInspect?: (agent: AgentUuid, section: ActivitySection) => void;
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
      <ul data-testid="descendant-tree" className="[--agent-row-surface:var(--background)]">
        {nodes.map((node) => <DescendantRow key={node.key} node={node} depth={0} {...handlers} />)}
        {unlisted > 0 && (
          <li className="px-2.5 py-1 text-xs text-muted-foreground">{`${unlisted} more`}</li>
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
  return (
    <li>
      <Popover.Root open={hoverOpen}>
        <Popover.Anchor asChild>
          <AgentRow
            depth={depth}
            working={node.working}
            activity={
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
            }
          >
            <AgentRowName
              className={agent && onSelect ? "cursor-pointer" : undefined}
              state={node.working ? STATUS_WORKING : null}
              onMouseEnter={onMouseEnter}
              onMouseLeave={onMouseLeave}
              onClick={agent && onSelect ? () => {
                dismissHover();
                onSelect(agent);
              } : undefined}
            >
              {descendantName(node)}
            </AgentRowName>
          </AgentRow>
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

function StartedNames({ title, names }: { title: string; names: readonly string[] }) {
  return (
    <div className="text-muted-foreground">
      <p>{title}</p>
      {names.map((name, index) => (
        <p key={index} className="truncate font-mono text-popover-foreground">{name}</p>
      ))}
    </div>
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
        {/* No dock lists what a descendant without a conversation started, so its card does. */}
        {!node.agent && node.shellsCount > 0 && (
          <StartedNames title={AGENT_ACTIVITIES.shells.label(node.shellsCount)} names={node.shells.map((shell) => shell.label ?? "(unnamed)")} />
        )}
        {node.schedulesCount > 0 && (
          <StartedNames
            title={AGENT_ACTIVITIES.schedules.label(node.schedulesCount)}
            names={node.agent ? [] : node.schedules.map((schedule) => schedule.name)}
          />
        )}
        {node.unread && <p className="text-muted-foreground">{"Unread message"}</p>}
        <AgentModelDetails model={node.model} effort={node.effort} />
      </div>
    </AgentHoverContent>
  );
}
