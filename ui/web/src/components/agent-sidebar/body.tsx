"use client";

import { useMemo } from "react";

import { AgentHoverGroup } from "@/components/agents/agent-row";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Spinner } from "@/components/ui/spinner";
import { visibleAgentTree } from "@/lib/agents/live-tree";
import { cn } from "@/lib/format/utils";

import { LiveAgentTree } from "./live-tree";
import type { InnerProps } from "./types";
import { FLEX, FLEX_1, MIN_H_0 } from "@/lib/layout/layout";

export function SidebarBody(props: InnerProps) {
  const { showHidden, isLoading } = props;
  const { liveAgents } = props;
  const { roots } = useMemo(() => visibleAgentTree(liveAgents ?? [], showHidden), [liveAgents, showHidden]);

  return (
    <AgentHoverGroup>
      <ScrollArea className={cn(FLEX_1, MIN_H_0)}>
        {isLoading && !liveAgents?.length ? (
          <div className={cn("items-center justify-center py-8", FLEX)}>
            <Spinner label={"Loading agents…"} />
          </div>
        ) : roots.length === 0 ? (
          <div className="px-4 py-4 text-xs text-muted-foreground">
            <p>{showHidden ? "No agents yet." : "No visible agents."}</p>
          </div>
        ) : (
          <ul className="py-1">
            <LiveAgentTree
              rows={roots}
              active={props.activeId}
              onSelect={props.onSelectLive}
              onInspectActivity={props.onInspectLiveActivity}
            />
          </ul>
        )}
      </ScrollArea>
    </AgentHoverGroup>
  );
}
