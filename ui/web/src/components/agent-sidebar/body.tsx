"use client";

import { useTranslations } from "next-intl";

import { AgentHoverGroup } from "@/components/agents/agent-row";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/format/utils";

import { LiveAgentTree } from "./live-tree";
import type { InnerProps } from "./types";
import { FLEX, FLEX_1, MIN_H_0 } from "@/lib/layout/layout";

export function SidebarBody(props: InnerProps) {
  const t = useTranslations("sidebar");
  const { showHidden, isLoading } = props;
  const liveAgents = props.liveAgents ?? [];
  const hasVisibleLiveAgents = liveAgents.some((agent) => showHidden || !agent.chat_view?.hidden);

  return (
    <AgentHoverGroup>
      <ScrollArea className={cn(FLEX_1, MIN_H_0)}>
        {isLoading && liveAgents.length === 0 ? (
          <div className={cn("items-center justify-center py-8", FLEX)}>
            <Spinner label={t("loadingAgents")} />
          </div>
        ) : !hasVisibleLiveAgents ? (
          <div className="px-4 py-4 text-xs text-muted-foreground">
            <p>{showHidden ? t("emptyAgents") : t("emptyVisibleAgents")}</p>
          </div>
        ) : (
          <ul className="py-1 px-1.5">
            <LiveAgentTree
              agents={liveAgents}
              showHidden={showHidden}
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
