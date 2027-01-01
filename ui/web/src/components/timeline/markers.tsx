"use client";

import {
  AlertTriangle,
  ArrowLeftRight,
  Hand,
  Info,
  NotebookText,
  PowerOff,
  RotateCw,
  Terminal,
  type LucideIcon,
} from "lucide-react";

import { ChatMarkdown, ConversationMarkdown } from "@/components/content/markdown";
import { cn } from "@/lib/format/utils";
import { harnessDisplayName } from "@/lib/harness/harness";

import {
  parseHarnessSwitch,
  type HarnessSwitch,
  type LifecycleTag,
  type MarkerClass,
} from "./model/marker-classify";


export interface MarkerVisual {
  readonly icon: LucideIcon;
  readonly title: string;
}

const LIFECYCLE_META: Record<
  LifecycleTag,
  { icon: LucideIcon; title: string }
> = {
  lifecycle_terminate: { icon: PowerOff, title: "Terminated" },
  lifecycle_restart: { icon: RotateCw, title: "Restarted" },
  lifecycle_interrupt: { icon: Hand, title: "Interrupted" },
  lifecycle_resurrect: { icon: RotateCw, title: "Resurrected" },
};

const HARNESS_SWITCH_META: MarkerVisual = {
  icon: ArrowLeftRight,
  title: "Harness switch",
};
function harnessSwitchVisual(transition: HarnessSwitch | null): MarkerVisual {
  if (transition === null) return HARNESS_SWITCH_META;
  const from = harnessDisplayName(transition.from);
  const to = harnessDisplayName(transition.to);
  return {
    icon: ArrowLeftRight,
    title: transition.from === transition.to
      ? `Runtime switch · ${to}`
      : `Harness switch · ${from} → ${to}`,
  };
}

export function harnessSwitchBody(payload: string): string {
  const parsed = parseHarnessSwitch(payload);
  if (parsed === null) return payload;
  const from = harnessDisplayName(parsed.from);
  const to = harnessDisplayName(parsed.to);
  return parsed.from === parsed.to
    ? `Runtime switched on ${to}${parsed.rest}`
    : `Harness switched from ${from} to ${to}${parsed.rest}`;
}

const MEMORY_META: MarkerVisual = { icon: NotebookText, title: "Memory" };
const BACKGROUND_TASK_META: MarkerVisual = {
  icon: Terminal,
  title: "Background task",
};
const NOTE_META: MarkerVisual = { icon: Info, title: "Note" };
const SYSTEM_NOTICE_META: MarkerVisual = {
  icon: Info,
  title: "System notice",
};
const ERROR_META: MarkerVisual = { icon: AlertTriangle, title: "Error" };

export function markerVisual(cls: MarkerClass): MarkerVisual {
  switch (cls.kind) {
    case "lifecycle":
      return LIFECYCLE_META[cls.tag];
    case "harness_switch":
      return harnessSwitchVisual(cls.transition);
    case "memory":
      return MEMORY_META;
    case "background_task":
      return BACKGROUND_TASK_META;
    case "note":
      return NOTE_META;
    case "system_notice":
      return SYSTEM_NOTICE_META;
    case "error":
      return ERROR_META;
  }
}

export function MarkerBody({ payload, format }: { payload: string; format?: "markdown" | "conversation-markdown" }) {
  if (format !== undefined) {
    const Markdown = format === "conversation-markdown" ? ConversationMarkdown : ChatMarkdown;
    return (
      <div className="text-[12px] leading-relaxed">
        <Markdown content={payload} />
      </div>
    );
  }
  return (
    <pre className="whitespace-pre-wrap [overflow-wrap:anywhere] font-mono text-[12px] leading-relaxed m-0">{payload}</pre>
  );
}

function EphemeralMarker({ label, isError = false }: { label: string; isError?: boolean }) {
  return (
    <div
      data-quote-body
      data-testid={isError ? "marker-error" : undefined}
      className={cn("whitespace-pre-wrap [overflow-wrap:anywhere] font-mono text-xs", isError ? "text-destructive" : "text-muted-foreground")}
    >
      {label}
    </div>
  );
}

export function ErrorMarkerBody({ payload }: { payload: string }) {
  const content = payload.startsWith("error:") ? payload.slice("error:".length) : payload;
  return <EphemeralMarker label={`[error] ${content}`} isError />;
}
