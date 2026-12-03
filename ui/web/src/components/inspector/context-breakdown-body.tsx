"use client";

import { useQuery, type UseQueryResult } from "@tanstack/react-query";
import { ChevronRight } from "lucide-react";
import { useTranslations } from "next-intl";
import { useState } from "react";

import { categoryColor } from "@/lib/context/category-colors";
import { errMsg } from "@/lib/contracts/errors";
import { approx, formatTokens } from "@/lib/format/format-number";
import type { ContextBreakdownResponse } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, FLEX_COL } from "@/lib/layout/layout";

import { SectionRows } from "./context-sections";
import { InlineError } from "@/components/ui/inline-error";
import { Spinner } from "@/components/ui/spinner";
import { useApi } from "@/lib/transport/transport-context";

// meiva:note
// The map's values are the translator's own keys, so a missing or misspelled message key is a type
// error at this table instead of a cast at the call site.
// meiva:link ui/web/src/docs/frontend-components/context-breakdown.md
type ContextBreakdownKey = Parameters<ReturnType<typeof useTranslations<"contextBreakdown">>>[0];

const CATEGORY_MESSAGE_KEY: Readonly<Record<string, ContextBreakdownKey | undefined>> = {
  system_prompt: "categories.system_prompt",
  compact_summary: "categories.compact_summary",
  cluster_memory: "categories.cluster_memory",
  agent_memory: "categories.agent_memory",

  system_notes: "categories.system_notes",
  user_input: "categories.user_input",
  agent_messages: "categories.agent_messages",

  reasoning: "categories.reasoning",
  output: "categories.output",
  tool_call: "categories.tool_call",
  tool_response: "categories.tool_response",
};

// meiva:note
// A transport failure may carry the gateway's HTTP status. The guard is what makes reading it safe:
// the value is an Error, the property exists, and it is a number; anything else answers null.
// meiva:link ui/web/src/docs/frontend-components/context-breakdown.md
function isStatusError(value: unknown): value is Error & { readonly status: number } {
  return value instanceof Error && "status" in value && typeof value.status === "number";
}

function httpStatus(error: unknown): number | null {
  return isStatusError(error) ? error.status : null;
}

// meiva:link ui/web/src/docs/frontend-components/context-breakdown.md
export function ContextBreakdownBody({
  agentId,
}: {
  agentId: number;
}) {
  const client = useApi();
  const query = useQuery({
    queryKey: ["context-breakdown", agentId] as const,
    queryFn: () => client.getContextBreakdown(agentId),
    staleTime: 10_000,

    refetchOnMount: "always",
  });
  return <BreakdownQuery query={query} />;
}

// meiva:link ui/web/src/docs/frontend-components/context-breakdown.md
function BreakdownQuery({
  query,
}: {
  query: UseQueryResult<ContextBreakdownResponse>;
}) {
  const t = useTranslations("contextBreakdown");
  const { data, isPending, isError, error, refetch } = query;

  if (isPending) {
    return (
      <div data-testid="context-breakdown-loading" className={cn("justify-center py-4", FLEX)}>
        <Spinner label={t("loading")} />
      </div>
    );
  }
  if (isError) {
    const message = errMsg(error);
    const isHttp = httpStatus(error) !== null || message.startsWith("HTTP ");
    const text = isHttp
      ? t("failedHttp", { message })
      : t("failedUnreachable", { message });
    return (
      <InlineError
        data-testid="context-breakdown-error"
        onRetry={() => void refetch()}
        retryLabel={t("retry")}
        retryTestId="context-breakdown-retry"
      >
        {text}
      </InlineError>
    );
  }
  return <BreakdownContent data={data} />;
}

// meiva:note
// Category shares use the input total. System-note markers and automation are merged only for display, with summed tokens and propagated estimation, then sorted by descending tokens. Unknown category names remain visible. Sections begin collapsed.
// meiva:link ui/web/src/docs/frontend-components/context-breakdown.md
function BreakdownContent({
  data,
}: {
  data: ContextBreakdownResponse;
}) {
  const t = useTranslations("contextBreakdown");

  const total = data.total_input_tokens;
  const categoryName = (kind: string) => {
    const messageKey = CATEGORY_MESSAGE_KEY[kind];
    return messageKey ? t(messageKey) : kind;
  };

  const categories: { key: string; tokens: number; estimated: boolean }[] = [];
  let systemNotesTokens = 0;
  let systemNotesEstimated = false;
  for (const c of data.categories) {
    if (c.kind === "context_note" || c.kind === "automation") {
      systemNotesTokens += c.tokens;
      systemNotesEstimated ||= c.estimated;
    } else {
      categories.push({ key: c.kind, tokens: c.tokens, estimated: c.estimated });
    }
  }
  if (systemNotesTokens > 0) {
    categories.push({ key: "system_notes", tokens: systemNotesTokens, estimated: systemNotesEstimated });
  }
  categories.sort((a, b) => b.tokens - a.tokens);

  const hasThresholds = data.max_input_tokens > 0 && data.hard_compact_tokens > 0;

  const [sectionsOpen, setSectionsOpen] = useState(false);

  if (total <= 0 && data.categories.length === 0) {
    return (
      <p data-testid="context-breakdown-empty" className="text-muted-foreground text-[11.5px]">
        {t("empty")}
      </p>
    );
  }

  return (
    <div className={cn("gap-2", FLEX, FLEX_COL)}>

      <p className="font-mono text-[11px] leading-[16px] text-muted-foreground tabular-nums" data-testid="context-breakdown-total">
        <span className="block">
          {approx(data.estimated)}
          {formatTokens(total)}
          {data.max_input_tokens > 0 ? ` / ${formatTokens(data.max_input_tokens)}` : ""}{" "}
          {t("tokensUnit")}
        </span>
        {hasThresholds ? (
          <span className="block text-[10.5px] text-muted-foreground/85">
            {t("thresholds", {
              soft: formatTokens(data.soft_compact_tokens),
              hard: formatTokens(data.hard_compact_tokens),
            })}
          </span>
        ) : null}
      </p>

      <ul className={cn("gap-0.5", FLEX, FLEX_COL)} data-testid="context-breakdown-categories">
        {categories.map((c) => (
          <li key={c.key} className={cn("items-center gap-2 px-1 py-0.5 text-[11px] leading-[16px]", FLEX)}>
            <span
              className="size-2 shrink-0 rounded-[2px]"
              style={{ backgroundColor: categoryColor(c.key) }}
            />
            <span className={cn("truncate text-foreground dark:text-[#f0ede7]", FLEX_1, "text-left")}>{categoryName(c.key)}</span>
            <span className="shrink-0 font-mono text-[11px] tabular-nums text-muted-foreground">
              {approx(c.estimated)}
              {formatTokens(c.tokens)}
              {total > 0 ? ` · ${((c.tokens / total) * 100).toFixed(2)}%` : ""}
            </span>
          </li>
        ))}
      </ul>

      {data.sections.length > 0 ? (
        <div className="border-t border-border pt-2">

          <div className={cn("mb-1 items-center text-[10.5px] font-medium uppercase tracking-wide text-muted-foreground/85", FLEX)}>
            <button
              type="button"
              data-testid="context-breakdown-sections-toggle"
              onClick={() => setSectionsOpen((o) => !o)}
              aria-expanded={sectionsOpen}
              aria-label={
              sectionsOpen
                ? t("collapse", { target: t("sections") })
                : t("expand", { target: t("sections") })
            }
              className="rounded-sm text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
            >
              <ChevronRight className={cn("size-3 transition-transform", sectionsOpen && "rotate-90")} />
            </button>
            {t("sections")}
          </div>
          {sectionsOpen ? <SectionRows nodes={data.sections} depth={0} /> : null}
        </div>
      ) : null}
    </div>
  );
}
