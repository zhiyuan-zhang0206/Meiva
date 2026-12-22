import type { Harness } from "@/lib/contracts/models";
import {
  validateLabelDraft,
  type CreateAgentHarnessOption,
  type CreateAgentMachineRow,
  type CreateAgentModelOption,
  type CreateAgentOptionsSnapshot,
  type CreateAgentSubmission,
} from "@/lib/contracts/types";

export interface CreateAgentDraft {
  readonly machine: string;
  readonly harness: Harness | null;
  readonly model: string | null;
  readonly effort: string | null;
  readonly label: string;
}

const HARNESS_LABELS: Record<Harness, string> = {
  meiva: "Meiva",
  claude_code: "Claude Code",
  codex: "Codex",
  antigravity: "Antigravity",
};

export function harnessLabel(harness: Harness): string {
  return HARNESS_LABELS[harness];
}

export function selectedMachine(
  options: CreateAgentOptionsSnapshot,
  machine: string,
): CreateAgentMachineRow | undefined {
  return options.machines.find((row) => row.node === machine);
}

export function selectedHarness(
  machine: CreateAgentMachineRow | undefined,
  harness: Harness | null,
): CreateAgentHarnessOption | undefined {
  if (!machine || harness === null) return undefined;
  return machine.harnesses.find((row) => row.harness === harness);
}

export function selectedModel(
  harness: CreateAgentHarnessOption | undefined,
  model: string | null,
): CreateAgentModelOption | undefined {
  if (!harness || model === null) return undefined;
  return usableModels(harness).find((row) => row.id === model);
}

export function usableModels(harness: CreateAgentHarnessOption | undefined): CreateAgentModelOption[] {
  return (harness?.models ?? []).filter((row) => !row.missing_credential);
}

/** Models the machine cannot run, by the credential it does not have. */
export function modelsMissingCredential(
  harness: CreateAgentHarnessOption | undefined,
): [string, CreateAgentModelOption[]][] {
  const groups = new Map<string, CreateAgentModelOption[]>();
  for (const row of harness?.models ?? []) {
    if (row.missing_credential) {
      groups.set(row.missing_credential, [...(groups.get(row.missing_credential) ?? []), row]);
    }
  }
  return [...groups];
}

/** Why no Agent can be created here, when every model on offer lacks its credential. */
export function noUsableModel(
  machine: CreateAgentMachineRow | undefined,
  harness: CreateAgentHarnessOption | undefined,
): string | null {
  if (!machine || !harness || harness.models.length === 0 || usableModels(harness).length > 0) return null;
  return `Machine ${machine.node} has no credential for any of these models. Add one to that machine's credentials file, or choose another harness or machine.`;
}

function pickInitialMachine(machines: readonly CreateAgentMachineRow[]): CreateAgentMachineRow | undefined {
  return (
    machines.find((row) => row.state === "responding" && row.harnesses.some((h) => h.launchable)) ??
    machines.find((row) => row.state === "responding") ??
    machines[0]
  );
}

function pickEffort(
  model: CreateAgentModelOption | undefined,
  preferred: string | null,
): string | null {
  if (!model || model.reasoning_effort_options.length === 0) return null;
  if (preferred !== null && model.reasoning_effort_options.includes(preferred)) return preferred;
  if (
    model.reasoning_effort_default !== null &&
    model.reasoning_effort_default !== undefined &&
    model.reasoning_effort_options.includes(model.reasoning_effort_default)
  ) {
    return model.reasoning_effort_default;
  }
  return model.reasoning_effort_options[0] ?? null;
}

export function reconcileDraft(
  options: CreateAgentOptionsSnapshot,
  current: CreateAgentDraft | null,
): CreateAgentDraft {
  const existingMachine = current ? selectedMachine(options, current.machine) : undefined;
  const machine =
    existingMachine?.state === "responding"
      ? existingMachine
      : pickInitialMachine(options.machines);
  const existingHarness = selectedHarness(machine, current?.harness ?? null);
  const harness =
    existingHarness?.launchable
      ? existingHarness
      : machine?.harnesses.find((row) => row.launchable);
  const existingModel = selectedModel(harness, current?.model ?? null);
  const model = existingModel ?? usableModels(harness).at(0);
  return {
    machine: machine?.node ?? "",
    harness: harness?.harness ?? null,
    model: model?.id ?? null,
    effort: pickEffort(model, current?.effort ?? null),
    label: current?.label ?? "",
  };
}

export function selectMachine(
  options: CreateAgentOptionsSnapshot,
  draft: CreateAgentDraft,
  node: string,
): CreateAgentDraft {
  return reconcileDraft(options, { ...draft, machine: node });
}

export function selectHarness(
  options: CreateAgentOptionsSnapshot,
  draft: CreateAgentDraft,
  harness: Harness,
): CreateAgentDraft {
  return reconcileDraft(options, { ...draft, harness });
}

export function selectModel(
  options: CreateAgentOptionsSnapshot,
  draft: CreateAgentDraft,
  model: string,
): CreateAgentDraft {
  return reconcileDraft(options, { ...draft, model });
}

export function selectEffort(draft: CreateAgentDraft, effort: string): CreateAgentDraft {
  return { ...draft, effort };
}

export function buildSubmission(
  options: CreateAgentOptionsSnapshot,
  draft: CreateAgentDraft,
):
  | { readonly ok: true; readonly submission: CreateAgentSubmission }
  | { readonly ok: false; readonly error: string } {
  const labelResult = validateLabelDraft(draft.label);
  if (!labelResult.ok) return labelResult;
  const machine = selectedMachine(options, draft.machine);
  if (machine?.state !== "responding") {
    return { ok: false, error: "Select an available machine." };
  }
  const harness = selectedHarness(machine, draft.harness);
  if (!harness?.launchable) {
    return { ok: false, error: "Select an available harness." };
  }
  const model = selectedModel(harness, draft.model);
  if (!model) {
    return { ok: false, error: noUsableModel(machine, harness) ?? "Select an available model." };
  }
  const effort =
    model.reasoning_effort_options.length > 0
      ? draft.effort
      : null;
  if (
    model.reasoning_effort_options.length > 0 &&
    (effort === null || !model.reasoning_effort_options.includes(effort))
  ) {
    return { ok: false, error: "Select a reasoning effort." };
  }
  return {
    ok: true,
    submission: {
      machine: machine.node,
      harness: harness.harness,
      model: model.id,
      reasoning_effort: effort,
      label: labelResult.value,
    },
  };
}

export function canSubmitDraft(
  options: CreateAgentOptionsSnapshot,
  draft: CreateAgentDraft,
  submitting: boolean,
): boolean {
  if (submitting) return false;
  return buildSubmission(options, draft).ok;
}
