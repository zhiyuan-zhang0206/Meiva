// The single query key for GET /api/status across the whole app: the sidebar
// SpawnButton poll, the agent-row + fleet-graph machine badges, and the
// settings Status + Config views. One key ⇒ TanStack dedupes co-mounted
// observers into ONE poll loop instead of several independent ones hitting
// the same endpoint (the connection-budget concern). The bare `["status"]`
// literal in those UI components is this same key by value — keep them in
// sync.
export const SYSTEM_STATUS_QUERY_KEY = ["status"] as const;
