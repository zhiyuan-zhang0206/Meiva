# Runtime timeline state

The browser keeps a bounded pool of V2 timelines by agent. A warm selection
can paint immediately. The pool prioritizes the selected agent and prewarms
eligible visible agents with bounded concurrency. Switching to an inactive
stream displays the server's empty page and its history notice.

`TimelineHead` triggers incremental reads through `after_seq`. Live
`TimelineDraft` events apply within the active epoch, context, and turn.
Reconnect and detected gaps trigger reconciliation. The gateway's
`scanned_through` cursor makes progress even through invisible or unavailable
events. Draft fences distinguish completed blocks from live overlays.

Older pages use the exclusive `before_seq` cursor. Reloaded bookmarks can
request the exact sequence with `around_seq`. A compact context change can
retain the previous visible window until the replacement covers its anchor.
The pool discards the least recently used entries when it reaches its limit.

The agent's token usage and pending input are separate React Query keys.
`conversation-snapshot` refreshes those keys after reconnect. A timeline
read does not own or reset them.
