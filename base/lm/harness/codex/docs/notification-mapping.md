# What an app-server notification becomes

`turns.NotificationKind` is the set of messages the bridge reads, and
`turns.inbound` classifies one by its method. This table is what each kind turns
into.

| app-server method | Bridge event |
|---|---|
| `item/agentMessage/delta` | `TextDelta`, `block` = the item's `itemId` (the id its `item/completed` and rollout row carry) |
| `item/completed` (`agentMessage`) | `AssistantText`; the `final_answer` phase also becomes the turn's reply text |
| `item/completed` (`userMessage`) | confirms foreground steering when the thread, turn and client message IDs match a pending request |
| `item/started` / `item/completed` (`commandExecution`) | `ToolUse` / `ToolResult` (`is_error` when the status is failed/declined or the exit code is non-zero) |
| `item/started` / `item/completed` (`fileChange`) | `ToolUse` / `ToolResult` named `patch` |
| `item/*` (`mcpToolCall`, `dynamicToolCall`, `webSearch`) | `ToolUse` / `ToolResult` |
| `item/started` / `item/completed` (`collabAgentToolCall`) | `ToolUse` / `ToolResult`, keyed by item ID with the operation and receiver status |
| `item/reasoning/summaryTextDelta`, `item/reasoning/textDelta` | nothing: a summary arrives whole just before its item completes, so streaming it shows nothing `item/completed` does not |
| `item/completed` (`reasoning`) | `ReasoningText` when text is available |
| `item/completed` (`contextCompaction`) | `ContextCompacted` |
| `thread/tokenUsage/updated` | per-turn `Usage`, accumulated by `turns.TurnRecord` into `SessionTotals`; `ContextUsage` from `last.totalTokens` and `modelContextWindow` |
| `turn/started` during launch | provisional interrupt target |
| `turn/completed` naming our turn | `TurnCompleted` (`status` → `subtype`, `interrupted` from the provider status) |
| `turn/completed` naming any other turn | `UnsolicitedOutput(source="turn/completed")` carrying that turn's reply |
| `error` with `willRetry=false`, naming our turn | `TurnFaulted` |
| `error` with `willRetry=false`, naming any other turn | `UnsolicitedOutput(source="error")` |

Child thread notifications update background work before the bridge filters by parent thread ID.
The parent's own tool calls and results stay on the bridge stream. Completion reports sent into the parent
conversation come from its rollout, using the provider's origin metadata. See [rollout rows](rollout.md#rows).

While a `thread/compact/start` is pending, the first new `turn/started` is attributed to that
compaction: its `item/completed` (`contextCompaction`) emits `ContextCompacted` and its
`turn/completed` completes the pending `compact()` call, without opening, settling or billing a
harness turn.

Plan, image, queue and rate-limit notifications have no timeline activity mapping.

The authoritative `turn/start` response binds the turn before
buffered notifications are dispatched.

A `TextDelta` carries `codex_reply` evidence only when the active parent's exact
thread and provider turn previously started that message item with explicit
`delivery: null`, whether its phase is commentary or the final answer. Completion
clears the item. The evidence says that the message belongs to this turn. The
recipient still needs the application's own visibility decision on the
corresponding reply block.


Parent: [the Codex app-server session bridge](codex.md).
