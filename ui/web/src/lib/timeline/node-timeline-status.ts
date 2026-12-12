export type TimelineBodyUnavailableReason =
  | "owner_unreachable"
  | "read_timeout"
  | "read_failed"
  | "record_pending";

export type AgentExecution = "running" | "idle" | "last_running" | "last_idle" | "unknown";
