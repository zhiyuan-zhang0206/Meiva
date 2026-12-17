"use client";

import { CheckCircle2, Circle, MinusCircle, PauseCircle } from "lucide-react";
import { useTranslations } from "next-intl";
import { useEffect, useRef } from "react";

import { WorkingRing } from "@/components/ui/working-ring";
import type { AgentStepsSnapshot, StepItem } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_1, MIN_W_0 } from "@/lib/layout/layout";

const DEFAULT_MAX_VISIBLE_ITEMS = 6;
const ROW_HEIGHT_REM = 2.0;

function StepIcon({ status }: { status: StepItem["status"] }) {
  switch (status) {
    case "done":
      return <CheckCircle2 aria-hidden className="size-3.5 shrink-0 text-muted-foreground/70" />;
    case "in_progress":
      return <WorkingRing className="text-foreground" />;
    case "blocked":
      return <PauseCircle aria-hidden className="size-3.5 shrink-0 text-amber-600 dark:text-amber-400" />;
    case "skipped":
      return <MinusCircle aria-hidden className="size-3.5 shrink-0 text-muted-foreground/50" />;
    case "pending":
      return <Circle aria-hidden className="size-3.5 shrink-0 text-muted-foreground/50" />;
  }
}

export function AgentStepsCard({ snapshot, maxWidthCss }: {
  snapshot: AgentStepsSnapshot | undefined;
  maxWidthCss?: string;
}) {
  const t = useTranslations("toUser");
  const activeRowRef = useRef<HTMLLIElement>(null);
  const steps = snapshot?.steps ?? [];
  const maxVisible = snapshot?.max_visible_items ?? DEFAULT_MAX_VISIBLE_ITEMS;
  const activeIndex = steps.findIndex((step) => step.status === "in_progress");
  const focusIndex = activeIndex >= 0 ? activeIndex : steps.findIndex((step) => step.status === "blocked");

  useEffect(() => {
    const row = activeRowRef.current;
    if (focusIndex >= 0 && steps.length > maxVisible && row && typeof row.scrollIntoView === "function") {
      row.scrollIntoView({ block: "nearest" });
    }
  }, [focusIndex, steps.length, maxVisible, snapshot?.updated_at]);

  if (steps.length === 0) return null;

  const scrollable = steps.length > maxVisible;
  const maxHeightCss = `${maxVisible * ROW_HEIGHT_REM}rem`;

  return (
    <section
      data-testid="agent-steps"
      aria-label={t("stepsLabel")}
      className="pointer-events-auto mx-auto w-full px-4 pb-2"
      style={maxWidthCss ? { maxWidth: maxWidthCss } : undefined}
    >
      <div className="rounded-xl border border-border/80 bg-background/95 shadow-xs">
        <ol
          data-testid="agent-steps-list"
          data-scrollable={scrollable ? "true" : "false"}
          className={cn("divide-y divide-border/40 px-3 py-1.5", scrollable && "overflow-y-auto")}
          style={scrollable ? { maxHeight: maxHeightCss } : undefined}
        >
          {steps.map((step, index) => (
            <li
              key={`${index}:${step.title}`}
              ref={index === focusIndex ? activeRowRef : undefined}
              data-step-status={step.status}
              className={cn("min-h-7 items-center gap-2 py-1 text-[13px] leading-[18px]", FLEX)}
            >
              <StepIcon status={step.status} />
              <div className={cn("items-baseline gap-1.5 truncate", FLEX_1, MIN_W_0, FLEX)}>
                <span
                  className={cn(
                    "truncate",
                    step.status === "in_progress" && "font-medium text-foreground",
                    step.status === "done" && "text-muted-foreground",
                    step.status === "blocked" && "font-medium text-foreground",
                    step.status === "pending" && "text-foreground/80",
                    step.status === "skipped" && "text-muted-foreground/70 line-through",
                  )}
                  title={step.title}
                >
                  {step.title}
                </span>
                {step.status === "blocked" && step.blocked_reason ? (
                  <span
                    className="truncate text-xs text-amber-700 dark:text-amber-300"
                    title={step.blocked_reason}
                  >
                    · {t("stepsBlockedPrefix")} {step.blocked_reason}
                  </span>
                ) : null}
              </div>
            </li>
          ))}
        </ol>
      </div>
    </section>
  );
}
