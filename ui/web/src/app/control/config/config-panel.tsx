"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { RefreshCw, X } from "lucide-react";
import { useTranslations } from "next-intl";
import { useCallback, useState } from "react";

import { InlineError } from "@/components/ui/inline-error";
import { Spinner } from "@/components/ui/spinner";
import { Switch } from "@/components/ui/switch";
import { errMsg } from "@/lib/contracts/errors";
import type { ConfigFieldView, ConfigWriteResult } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";
import { useApi } from "@/lib/transport/transport-context";

import { useSectionVisible } from "../visibility";

const GENERAL_CONFIG_ENV_VARS = new Set(["MEIVA_FAST_ACKNOWLEDGEMENT"]);
const CONFIG_QUERY_KEY = ["config"] as const;

function restartLabel(
  target: string,
  t: ReturnType<typeof useTranslations<"config">>,
): string {
  switch (target) {
    case "agent":
      return t("agentProcess");
    case "ops":
      return t("opsDaemon");
    case "gateway":
      return t("gatewayProcess");
    case "all":
      return t("allProcesses");
    default:
      return target;
  }
}

export default function ConfigPanel() {
  const client = useApi();
  const t = useTranslations("config");
  const qc = useQueryClient();
  const visible = useSectionVisible();

  const { data, isLoading, error, refetch } = useQuery({
    queryKey: CONFIG_QUERY_KEY,
    queryFn: () => client.getConfig(),
    enabled: visible,
  });

  const [saveError, setSaveError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const [restartTargets, setRestartTargets] = useState<string[]>([]);

  const applyWriteResult = useCallback((name: string, result: ConfigWriteResult) => {
    const failures: Record<string, string> = {};
    const names = new Set([name, ...Object.keys(result.results)]);
    for (const key of names) {
      const verdict = Object.hasOwn(result.results, key) ? result.results[key] : undefined;
      if (verdict?.ok === false) failures[key] = verdict.reason ?? "rejected";
    }
    setFieldErrors((prev) => ({
      ...Object.fromEntries(Object.entries(prev).filter(([k]) => !names.has(k))),
      ...failures,
    }));
    setRestartTargets(
      Object.values(result.results).some((field) => field.ok) ? result.restart_required : [],
    );
    setSaveError(result.applied ? null : `Save failed for: ${Object.keys(failures).join(", ")}`);
  }, []);

  const toggleBool = useMutation({
    mutationFn: async ({ name, value }: { name: string; value: boolean }) => {
      const result = await client.putConfig({ [name]: value });
      return { name, result };
    },
    onSuccess: ({ name, result }) => applyWriteResult(name, result),
    onError: (err: unknown) => {
      setSaveError(`Save failed: ${errMsg(err)}`);
    },
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: CONFIG_QUERY_KEY });
    },
  });

  if (isLoading) {
    return <Spinner className="size-4" label={t("loading")} />;
  }
  if (error && !data) {
    return (
      <InlineError onRetry={() => void refetch()}>
        {t("couldntLoad")}
      </InlineError>
    );
  }
  if (!data) return null;

  const fields = data.fields.filter(
    (field) => field.scope !== "host" && GENERAL_CONFIG_ENV_VARS.has(field.env_var),
  );
  if (fields.length === 0) return null;

  return (
    <div className="space-y-4">
      <div
        id="config-communication"
        className="scroll-mt-4"
        data-testid="config-group-config-communication"
      >
        <h3 className="mb-2 text-sm font-semibold text-muted-foreground">
          {t("workingTogether")}
        </h3>
        <div className="divide-y divide-border rounded-md border border-border">
          {fields.map((field) => (
            <GeneralConfigRow
              key={field.name}
              field={field}
              fieldError={fieldErrors[field.name] ?? null}
              busy={toggleBool.isPending}
              onToggle={(value) => {
                setFieldErrors((prev) =>
                  Object.fromEntries(Object.entries(prev).filter(([k]) => k !== field.name)),
                );
                toggleBool.mutate({ name: field.name, value });
              }}
            />
          ))}
        </div>
      </div>

      {saveError && <InlineError>{saveError}</InlineError>}

      {restartTargets.length > 0 && (
        <div
          role="status"
          className={cn(
            "fixed bottom-6 right-6 z-50 max-w-[min(28rem,calc(100vw-3rem))] items-start gap-3 rounded-xl border border-border bg-popover p-4 text-sm text-popover-foreground shadow-lg",
            FLEX,
          )}
        >
          <RefreshCw aria-hidden className="mt-0.5 size-4 shrink-0 text-muted-foreground" />
          <span>
            {t("restartAfterSave", {
              targets: restartTargets.map((target) => restartLabel(target, t)).join(", "),
            })}
          </span>
          <button
            type="button"
            aria-label={t("dismissReminder")}
            onClick={() => setRestartTargets([])}
            className="shrink-0 rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
          >
            <X aria-hidden className="size-4" />
          </button>
        </div>
      )}
    </div>
  );
}

function GeneralConfigRow({
  field,
  fieldError,
  busy,
  onToggle,
}: {
  field: ConfigFieldView;
  fieldError: string | null;
  busy: boolean;
  onToggle: (value: boolean) => void;
}) {
  const t = useTranslations("config");
  const editable = field.writable;
  const capabilityBlocked = field.field_type === "bool" && field.can_enable === false;

  return (
    <div
      id={`config-field-${field.name}`}
      className={cn(
        "items-center justify-between gap-4 px-3 py-2.5 scroll-mt-12",
        FLEX,
        !editable && "bg-muted/40",
      )}
    >
      <div className={cn("space-y-0.5", FLEX_1, MIN_W_0)}>
        <div className={cn("flex-wrap items-center gap-2", FLEX)}>
          <span className="text-sm font-medium break-words">{field.label}</span>
          {!editable && <span className="text-xs text-muted-foreground">{t("readOnly")}</span>}
        </div>
        {field.help_text && (
          <p className="text-xs leading-snug text-muted-foreground">{field.help_text}</p>
        )}
        {editable && capabilityBlocked && field.reason && (
          <p
            className="text-[11px] italic text-muted-foreground"
            data-testid={`capability-${field.name}`}
          >
            {field.reason}
          </p>
        )}
        {fieldError && (
          <p className="text-[11px] text-destructive" data-testid={`error-${field.name}`}>
            {fieldError}
          </p>
        )}
      </div>

      <Switch
        checked={Boolean(field.current_value)}
        disabled={!editable || busy || capabilityBlocked}
        data-testid={`toggle-${field.name}`}
        aria-label={field.label}
        onCheckedChange={onToggle}
      />
    </div>
  );
}
