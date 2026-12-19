"use client";

import {
  AlertTriangle,
  ArrowLeftRight,
  GitFork,
  Hand,
  Info,
  NotebookText,
  PowerOff,
  RotateCw,
  Terminal,
  type LucideIcon,
} from "lucide-react";

import { ChatMarkdown } from "@/components/content/markdown";
import { cn } from "@/lib/format/utils";
import { harnessDisplayName } from "@/lib/harness/harness";

import {
  isSilentEphemeralPayload,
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
  lifecycle_fork: { icon: GitFork, title: "Forked" },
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
    title: `Harness switch · ${from} → ${to}`,
  };
}

export function harnessSwitchBody(payload: string): string {
  const parsed = parseHarnessSwitch(payload);
  if (parsed === null) return payload;
  const from = harnessDisplayName(parsed.from);
  const to = harnessDisplayName(parsed.to);
  return `Switched harness: ${from} → ${to}${parsed.tail}${parsed.rest}`;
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
const UNRECOGNIZED_META: MarkerVisual = {
  icon: AlertTriangle,
  title: "Unrecognized system_marker",
};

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
    case "unrecognized":
      return UNRECOGNIZED_META;
  }
}

export function MarkerBody({ payload, markdown = false }: { payload: string; markdown?: boolean }) {
  if (markdown) {
    return (
      <div className="text-[12px] leading-relaxed">
        <ChatMarkdown content={payload} />
      </div>
    );
  }
  return (
    <pre className="whitespace-pre-wrap [overflow-wrap:anywhere] font-mono text-[12px] leading-relaxed m-0">{payload}</pre>
  );
}

// meiva:note
// The marker vocabulary is generated from the backend NoteTag, so a non-null source this
// build does not know is a tag newer than the loaded page; reloading picks it up. A null
// source is an untagged message, which no reload fixes.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/markers.md
export function UnknownMarkerChip({
  source,
  payload,
  showHeading = true,
}: {
  source: string | null;
  payload: string;
  showHeading?: boolean;
}) {
  console.warn("[timeline] unrecognized system_marker", { source, payload });
  return (
    <div
      data-testid="marker-unrecognized"
      className="border-l-2 border-destructive/60 bg-destructive/10 text-destructive rounded-r-sm px-3 py-2"
    >
      {showHeading ? (
        <div className="text-[11px] font-mono uppercase tracking-widest mb-1">
          Unrecognized system_marker
        </div>
      ) : null}
      {source !== null ? (
        <div data-testid="marker-unrecognized-reload" className="text-[12px] mb-1">
          This page is older than the server. Reload to show this note.
        </div>
      ) : null}
      <div className="text-[11px] font-mono opacity-70 mb-1">
        source = {source === null ? "null" : JSON.stringify(source)}
      </div>
      <pre data-quote-body className="whitespace-pre-wrap [overflow-wrap:anywhere] font-mono text-[12px] leading-relaxed m-0">{payload}</pre>
    </div>
  );
}

function EphemeralMarker({ label, isError = false }: { label: string; isError?: boolean }) {
  return (
    <div
      data-quote-body
      data-testid={isError ? "marker-error" : undefined}
      className={cn("font-mono text-xs", isError ? "text-destructive" : "text-muted-foreground")}
    >
      {label}
    </div>
  );
}

export function ErrorMarkerBody({ payload }: { payload: string }) {
  const content = payload.startsWith("error:") ? payload.slice("error:".length) : payload;
  return <EphemeralMarker label={`[error] ${content}`} isError />;
}

// meiva:link ui/web/src/docs/frontend-components/timeline-view/markers.md
export function EphemeralSystemMarker({
  source,
  payload,
}: {
  source: string | null;
  payload: string;
}) {
  if (isSilentEphemeralPayload(payload)) return null;
  if (payload.startsWith("error:")) {
    return <ErrorMarkerBody payload={payload} />;
  }
  if (payload.startsWith("status:")) {
    return <EphemeralMarker label={payload.slice("status:".length)} />;
  }
  return <UnknownMarkerChip source={source} payload={payload} />;
}
