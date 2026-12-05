# Hook directory (`lib/use-*.ts`)

| hook | data |
|---|---|
| `useAgents` | Bounded roster with ancestor closure, selected-agent detail by ID, and agent actions |
| `useRuntimeTimeline` | Selected V2 event stream, live drafts, and older pages by sequence |
| `useTokenUsage` | selected context occupancy (abortable cold read + SSE token_usage; a retained snapshot seeds a switch back and the shared composed reconcile refreshes it) |
| `usePendingMessages` | selected pending inbound queue with abortable reads and bounded queue-event hint repair (the open gap belongs to the shared composed reconcile); the page hides items already visible in the timeline (an external-harness chat still pending while the timeline carries it, #3683) |
| `useAgentReconcile` | Refreshes pending inbounds and token usage from `GET /api/agents/{id}/conversation-snapshot` on reattach |

Message POSTs are bounded across both headers and body consumption. A timeout,
transport loss, 429, or 5xx is an ambiguous outcome: the client looks up the
same `Idempotency-Key` through `/messages/reconcile`, may resubmit the original
body once under that same key, and never silently generates a replacement key.
The returned `inbound_id` is the durable receipt; exhaustion leaves the draft in
the editable composer with a receipt warning. Sending the unchanged draft reuses
its key; changed content or attachments receive a new key.
| `useClusterHealth` | cluster paused polling + SSE reconnect coordination |
| `useHarnessAvailability*` / `useRefreshHarnessAvailability` (`lib/harness/use-harness-availability.ts`) | GET reads only the last per-machine snapshot, cached in Query with `staleTime: Infinity`; there is no sidebar warm-up. The explicit Refresh action above Spawn POSTs to `/harnesses/refresh` for all ready runner machines at once, replacing each machine’s query data as it resolves. The gateway retains the last success and coalesces concurrent refresh probes; reads and reloads never probe. |
| `useQuestions` | the fleet's unresolved questions (`GET /api/questions`, `awaiting`), read by the question bar above the composer; question_* events invalidate-refetch |
| ~~`usePrefetchTimelines`~~ | removed (Aw-Snap fix) — the fleet-wide full-timeline prefetch retained one ~128KB system prompt + history per agent for gcTime=30min, the dominant renderer-heap source; timelines now fetch on demand when an agent is opened |
| `useStreamReveal` (`lib/timeline/reveal/use-stream-reveal.ts`) | what a streaming row displays, decoupled from what has arrived: a read pointer follows the store's text at `backlog / τ`, committed to React at the markdown/Prism parse budget (see [stream reveal](../frontend-components/timeline-view/stream-reveal.md)) |
| `useStreamEdgeFade` | paints the soft leading edge on the revealed text (CSS Custom Highlight API; absent API or reduced motion → plain smooth reveal) |
| `useUserSettings` | server-side user preferences (`user_settings` table) |
| `useMediaQuery` / `useIsLarge` | responsive breakpoints |
