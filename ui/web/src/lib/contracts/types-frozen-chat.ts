import type { components } from "./types-generated";

export const INSPECTOR_ACTIVITY_WINDOWS = [null, 0, 1, 24, 168] as const;

export interface FrozenChatAgent {
  readonly agent: string;
  readonly alias: string;
  readonly label: string | null;
  readonly parent_alias: string | null;
  readonly owner: string;
  readonly original_machine: string | null;
  readonly harness: "meiva" | "claude_code" | "codex" | "antigravity";
}

export interface FrozenChatRoster {
  readonly agents: readonly FrozenChatAgent[];
  readonly snapshot_at: string;
  readonly manifest_sha256?: string;
}

export interface FrozenInspectorFacts {
  readonly state: "ready";
  readonly alias: string;
  readonly agent: string;
  readonly owner: string;
  readonly manifest_sha256: string;
  readonly harness: FrozenChatAgent["harness"];
  readonly spawned_at?: string | null;
  readonly llm_model?: string | null;
  readonly reasoning_effort?: string | null;
  readonly activity?: {
    readonly as_of: string;
    readonly windows: readonly components["schemas"]["AgentInspectStatistics"][];
  };
}

export interface FrozenChatTimelineEntry {
  readonly id: string;
  readonly legacy_id: string;
  readonly kind: "input" | "reply";
  readonly created_at: string;
  readonly content: string | null;
  readonly reply_unavailable: boolean;
  readonly attachment_unavailable: boolean;
  readonly seen: boolean | null;
}

export interface FrozenChatTimelinePage {
  readonly entries: readonly FrozenChatTimelineEntry[];
  readonly next_after_id: string | null;
}

export interface FrozenChatTimelineOptions {
  readonly agentId: number;
  readonly snapshotAt: string;
  readonly manifestSha256?: string;
  readonly direction: "tail" | "older" | "forward" | "around";
  readonly headSeq?: string;
  readonly afterSeq?: string;
  readonly throughSeq?: string;
}
