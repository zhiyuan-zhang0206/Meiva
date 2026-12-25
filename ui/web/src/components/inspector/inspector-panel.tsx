"use client";

import { ScrollArea } from "@/components/ui/scroll-area";
import type { LiveInspectorMetadata } from "@/lib/contracts/types";
import type { LiveContextUsage } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { formatTokens } from "@/lib/format/format-number";
import { FLEX_1, MIN_H_0 } from "@/lib/layout/layout";

import { CurrentCostActivitySection } from "./inspector-cost-section";
import { ContextMeter } from "./context-meter";
import { ConfigurationSection } from "./inspector-configuration-section";
import { Metric, Section } from "./inspector-section";
import { Gauge } from "lucide-react";

export function CurrentInspector({ metadata }: { metadata: LiveInspectorMetadata }) {
  return (
    <ScrollArea data-testid="shared-inspector" className={cn("text-[11.5px]", MIN_H_0, FLEX_1)}>
      <div className="space-y-3.5 px-4 py-3">
        <ConfigurationSection
          machine={metadata.node}
          harness={metadata.harness}
          model={metadata.llm_model}
          effort={metadata.reasoning_effort}
          forkSource={metadata.fork_source_agent}
        />
        <ContextSection usage={metadata.context_usage} />
        <CurrentCostActivitySection />
      </div>
    </ScrollArea>
  );
}

function ContextSection({ usage }: { readonly usage: LiveContextUsage | undefined }) {
  if (usage === undefined || usage.used_tokens <= 0) return null;
  const max = usage.window_tokens ?? 0;
  const hasWindow = max > 0;
  const percent = hasWindow
    ? `${((Math.min(usage.used_tokens, max) / max) * 100).toFixed(1)}%`
    : "—";
  return (
    <Section icon={<Gauge className="size-3" />} title="Context" badge={percent}>
      <div className="space-y-1.5">
        <div className="relative px-0.5 py-1">
          <ContextMeter
            contextTokens={usage.used_tokens}
            maxContextTokens={max}
            showText={!hasWindow}
          />
        </div>
        <div className="grid grid-cols-2 gap-1">
          <Metric
            label="Used / window"
            value={hasWindow
              ? `${formatTokens(usage.used_tokens)} / ${formatTokens(max)}`
              : formatTokens(usage.used_tokens)}
            valueTestId="inspector-context-used"
          />
        </div>
      </div>
    </Section>
  );
}
