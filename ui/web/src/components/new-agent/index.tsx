"use client";

import { useQuery } from "@tanstack/react-query";
import { Loader2 } from "lucide-react";
import { useMemo, useState, type ComponentProps, type ComponentType, type SubmitEvent } from "react";

import type { HeaderBar as HeaderBarComponent } from "@/components/shell/header-bar";
import { InlineError } from "@/components/ui/inline-error";
import { Spinner } from "@/components/ui/spinner";
import { errMsg } from "@/lib/contracts/errors";
import { modelLabel, reasoningEffortLabel } from "@/lib/contracts/models";
import { validateLabelDraft, type CreateAgentHarnessOption, type CreateAgentResult } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, FLEX_COL, MIN_H_0, MIN_W_0, OVERFLOW_HIDDEN } from "@/lib/layout/layout";
import { RETRY } from "@/lib/shared-copy";
import { useApi } from "@/lib/transport/transport-context";

import {
  buildSubmission,
  canSubmitDraft,
  harnessLabel,
  modelsMissingCredential,
  noUsableModel,
  reconcileDraft,
  selectEffort,
  selectHarness,
  selectMachine,
  selectModel,
  selectedHarness,
  selectedMachine,
  selectedModel,
  usableModels,
  type CreateAgentDraft,
} from "./selection";

const PILL_BASE_CLASS =
  "inline-flex items-center rounded-md border px-2.5 py-1 text-xs leading-4 transition-colors focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const PILL_ACTIVE_CLASS = "bg-primary text-primary-foreground border-primary font-medium";
const PILL_INACTIVE_CLASS = "border-border text-muted-foreground hover:bg-accent/70 hover:text-foreground";
const PILL_DISABLED_CLASS = "border-border/60 text-muted-foreground/45 cursor-not-allowed";

export interface NewAgentViewProps {
  onOpenSidebar: () => void;
  sidebarCollapsed?: boolean;
  onToggleSidebar?: () => void;
  onCreated: (result: CreateAgentResult) => void | Promise<void>;
  HeaderBar: ComponentType<ComponentProps<typeof HeaderBarComponent>>;
}

function FormRow({ label, htmlFor, children }: {
  label: string;
  htmlFor?: string;
  children: React.ReactNode;
}) {
  return (
    <div className={cn("gap-2 px-4 py-3 sm:flex-row sm:items-start sm:gap-4", FLEX, FLEX_COL)}>
      {htmlFor ? (
        <label
          htmlFor={htmlFor}
          className="w-20 shrink-0 pt-1 text-xs font-medium text-muted-foreground"
        >
          {label}
        </label>
      ) : (
        <span className="w-20 shrink-0 pt-1 text-xs font-medium text-muted-foreground">
          {label}
        </span>
      )}
      <div className={cn(MIN_W_0, FLEX_1)}>{children}</div>
    </div>
  );
}

function ModelChoices({ harness, selected, onSelect }: {
  harness: CreateAgentHarnessOption | undefined;
  selected: string | null;
  onSelect: (model: string) => void;
}) {
  const usable = usableModels(harness);
  return (
    <div role="group" aria-label="Model" className={cn("gap-3", FLEX, FLEX_COL)}>
      {usable.length > 0 ? (
        <div className={cn("flex-wrap gap-1.5", FLEX)}>
          {usable.map((row) => {
            const active = row.id === selected;
            return (
              <button
                key={row.id}
                type="button"
                aria-pressed={active}
                title={row.id}
                className={cn(PILL_BASE_CLASS, active ? PILL_ACTIVE_CLASS : PILL_INACTIVE_CLASS)}
                onClick={() => { onSelect(row.id); }}
              >
                {modelLabel(row.id)}
              </button>
            );
          })}
        </div>
      ) : null}
      {modelsMissingCredential(harness).map(([credential, rows]) => (
        <div key={credential} role="group" aria-label={`No ${credential}`}>
          <p className="mb-1.5 text-xs text-muted-foreground">No {credential}</p>
          <div className={cn("flex-wrap gap-1.5", FLEX)}>
            {rows.map((row) => (
              <button
                key={row.id}
                type="button"
                disabled
                title={row.id}
                className={cn(PILL_BASE_CLASS, PILL_DISABLED_CLASS)}
              >
                {modelLabel(row.id)}
              </button>
            ))}
          </div>
        </div>
      ))}
      {!harness || harness.models.length === 0 ? (
        <span className="pt-1 text-xs text-muted-foreground">No models available</span>
      ) : null}
    </div>
  );
}

export function NewAgentView({
  onOpenSidebar,
  sidebarCollapsed,
  onToggleSidebar,
  onCreated,
  HeaderBar,
}: NewAgentViewProps) {
  const api = useApi();
  const [rawDraft, setRawDraft] = useState<CreateAgentDraft | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  const optionsQuery = useQuery({
    queryKey: ["agent-creation", "options"],
    queryFn: ({ signal }) => api.agentCreation.options(signal),
    staleTime: 30_000,
    retry: false,
  });

  const options = optionsQuery.data;
  const draft = useMemo(
    () => (options ? reconcileDraft(options, rawDraft) : null),
    [options, rawDraft],
  );
  const machineRow = options && draft ? selectedMachine(options, draft.machine) : undefined;
  const harnessRow = selectedHarness(machineRow, draft?.harness ?? null);
  const modelRow = selectedModel(harnessRow, draft?.model ?? null);
  const unusable = noUsableModel(machineRow, harnessRow);
  const labelValidation = draft ? validateLabelDraft(draft.label) : { ok: true as const, value: "" };
  const canSubmit = options && draft ? canSubmitDraft(options, draft, submitting) : false;

  const handleSubmit = async (event: SubmitEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!options || !draft || submitting) return;
    const built = buildSubmission(options, draft);
    if (!built.ok) {
      setSubmitError(built.error);
      return;
    }
    setSubmitting(true);
    setSubmitError(null);
    try {
      const created = await api.agentCreation.create(built.submission);
      await onCreated(created);
    } catch (error: unknown) {
      setSubmitError(errMsg(error));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <section
      data-testid="new-agent-view"
      className={cn("relative bg-background", FLEX, FLEX_COL, FLEX_1, MIN_H_0, MIN_W_0, OVERFLOW_HIDDEN)}
    >
      <HeaderBar
        // eslint-disable-next-line local/sentence-case -- approved New Agent view title
        label="New Agent"
        onOpenSidebar={onOpenSidebar}
        sidebarCollapsed={sidebarCollapsed}
        onToggleSidebar={onToggleSidebar}
      />
      <div className={cn("overflow-y-auto px-4 pt-16 pb-10", FLEX_1, MIN_H_0)}>
        <div className={cn("mx-auto w-full max-w-[600px] rounded-xl border border-border bg-card shadow-sm", OVERFLOW_HIDDEN)}>
          {optionsQuery.isPending ? (
            <div className={cn("items-center justify-center gap-2 px-4 py-10 text-xs text-muted-foreground", FLEX)}>
              <Spinner label="Loading options…" />
            </div>
          ) : optionsQuery.isError || !options || !draft ? (
            <div className="p-4">
              <InlineError
                onRetry={() => { void optionsQuery.refetch(); }}
                retryDisabled={optionsQuery.isFetching}
                retryLabel={RETRY}
              >
                Could not load agent creation options.
              </InlineError>
            </div>
          ) : (
            <form onSubmit={(event) => { void handleSubmit(event); }}>
              <div className="divide-y divide-border">
                <FormRow label="Machine">
                  <div role="group" aria-label="Machine" className={cn("flex-wrap gap-1.5", FLEX)}>
                    {options.machines.map((row) => {
                      const active = row.node === draft.machine;
                      const disabled = row.state !== "responding";
                      return (
                        <button
                          key={row.node}
                          type="button"
                          disabled={disabled}
                          aria-pressed={active}
                          title={disabled ? (row.error ?? "Unavailable") : undefined}
                          className={cn(
                            PILL_BASE_CLASS,
                            disabled ? PILL_DISABLED_CLASS : active ? PILL_ACTIVE_CLASS : PILL_INACTIVE_CLASS,
                          )}
                          onClick={() => {
                            setSubmitError(null);
                            setRawDraft(selectMachine(options, draft, row.node));
                          }}
                        >
                          {row.node}
                        </button>
                      );
                    })}
                  </div>
                </FormRow>

                <FormRow label="Harness">
                  <div role="group" aria-label="Harness" className={cn("flex-wrap gap-1.5", FLEX)}>
                    {(machineRow?.harnesses ?? []).map((row) => {
                      const active = row.harness === draft.harness;
                      const disabled = !row.launchable;
                      return (
                        <button
                          key={row.harness}
                          type="button"
                          disabled={disabled}
                          aria-pressed={active}
                          title={disabled ? (row.reason ?? "Unavailable") : undefined}
                          className={cn(
                            PILL_BASE_CLASS,
                            disabled ? PILL_DISABLED_CLASS : active ? PILL_ACTIVE_CLASS : PILL_INACTIVE_CLASS,
                          )}
                          onClick={() => {
                            setSubmitError(null);
                            setRawDraft(selectHarness(options, draft, row.harness));
                          }}
                        >
                          {harnessLabel(row.harness)}
                        </button>
                      );
                    })}
                    {machineRow?.harnesses.length === 0 ? (
                      <span className="pt-1 text-xs text-muted-foreground">No harnesses available</span>
                    ) : null}
                  </div>
                </FormRow>

                <FormRow label="Model">
                  <ModelChoices
                    harness={harnessRow}
                    selected={draft.model}
                    onSelect={(model) => {
                      setSubmitError(null);
                      setRawDraft(selectModel(options, draft, model));
                    }}
                  />
                </FormRow>

                <FormRow label="Effort">
                  <div role="group" aria-label="Effort" className={cn("flex-wrap gap-1.5", FLEX)}>
                    {modelRow && modelRow.reasoning_effort_options.length > 0 ? (
                      modelRow.reasoning_effort_options.map((level) => {
                        const active = level === draft.effort;
                        return (
                          <button
                            key={level}
                            type="button"
                            aria-pressed={active}
                            className={cn(
                              PILL_BASE_CLASS,
                              active ? PILL_ACTIVE_CLASS : PILL_INACTIVE_CLASS,
                            )}
                            onClick={() => {
                              setSubmitError(null);
                              setRawDraft(selectEffort(draft, level));
                            }}
                          >
                            {reasoningEffortLabel(level)}
                          </button>
                        );
                      })
                    ) : (
                      <span className="pt-1 text-xs text-muted-foreground">Not configurable</span>
                    )}
                  </div>
                </FormRow>

                <FormRow label="Label" htmlFor="new-agent-label">
                  <input
                    id="new-agent-label"
                    type="text"
                    value={draft.label}
                    placeholder="Optional"
                    autoCorrect="off"
                    autoCapitalize="none"
                    spellCheck={false}
                    className="w-full rounded-md border border-border bg-background px-2.5 py-1.5 text-sm text-foreground placeholder:text-muted-foreground/60 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                    onChange={(event) => {
                      setSubmitError(null);
                      setRawDraft({ ...draft, label: event.target.value });
                    }}
                  />
                  {!labelValidation.ok ? (
                    <p role="alert" className="mt-1.5 text-xs text-destructive">
                      {labelValidation.error}
                    </p>
                  ) : null}
                </FormRow>
              </div>

              <div className={cn("items-center justify-between gap-3 border-t border-border px-4 py-3", FLEX)}>
                <div className={cn(MIN_W_0, FLEX_1)}>
                  {submitError ? (
                    <p role="alert" className="text-xs text-destructive">
                      {submitError}
                    </p>
                  ) : unusable ? (
                    <p className="text-xs text-muted-foreground">{unusable}</p>
                  ) : null}
                </div>
                <button
                  type="submit"
                  disabled={!canSubmit}
                  data-testid="new-agent-submit"
                  className={cn(
                    "inline-flex shrink-0 items-center justify-center gap-1.5 rounded-md bg-primary px-3.5 py-1.5 text-xs font-medium text-primary-foreground transition-colors",
                    canSubmit ? "hover:bg-primary/90" : "opacity-50 cursor-not-allowed",
                  )}
                >
                  {submitting ? <Loader2 aria-hidden className="size-3.5 animate-spin" /> : null}
                  <span>{submitting ? "Creating…" : "Create"}</span>
                </button>
              </div>
            </form>
          )}
        </div>
      </div>
    </section>
  );
}
