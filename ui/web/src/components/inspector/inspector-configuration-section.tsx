"use client";

import { SlidersHorizontal } from "lucide-react";

import { Metric, Section } from "@/components/inspector/inspector-section";
import { modelLabel } from "@/lib/contracts/models";
import { formatEffortDisplayName, formatHarnessDisplayName } from "@/lib/format/config/config-display";

// meiva:note
// The live node reports the model and reasoning effort it runs with; an unknown value reads "—".
export function ConfigurationSection({ machine, harness, model, effort, forkSource }: {
  machine: string;
  harness: string;
  model?: string;
  effort?: string;
  forkSource?: string;
}) {
  const resolvedMachine = machine.length > 0 ? machine : null;
  const resolvedHarness = harness.length > 0 ? formatHarnessDisplayName(harness) : null;
  const resolvedModel = model ? modelLabel(model) : null;
  const resolvedEffort = effort ? formatEffortDisplayName(effort) : null;

  return (
    <Section
      icon={<SlidersHorizontal className="size-3" />}
      title="Configuration"
    >
      <div className="grid grid-cols-2 gap-1">
        <Metric label="Machine" value={resolvedMachine ?? "—"} />
        <Metric label="Harness" value={resolvedHarness ?? "—"} />
        <Metric label="Model" value={resolvedModel ?? "—"} />
        <Metric label="Effort" value={resolvedEffort ?? "—"} />
        {forkSource && (
          <Metric label="Forked from" value={forkSource.slice(0, 8)} valueTestId="inspector-fork-source" />
        )}
      </div>
    </Section>
  );
}
