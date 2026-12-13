# Runtime timeline state

The browser keeps a bounded pool of V2 timelines by agent. A warm selection
can paint immediately. The pool prioritizes the selected agent and prewarms
eligible visible agents with bounded concurrency. On selection, the sidebar
highlights the target immediately. The title, timeline, Inspector, and
composer all use the same conversation ID. If the target's prewarm is still
in flight, the previous ready conversation stays on screen and its composer
is temporarily inactive. It switches as a unit when the target is ready, or
after 300 ms with the target's normal loading state. The short deadline
keeps the existing conversation visible through quick prewarms and bounds
the wait for longer ones. Switching to an inactive stream displays the
server's empty page and its history notice. Attention reports, active-agent
events, and relative Markdown resources follow the presented conversation.
Inspector activity requests carry the selected agent ID and wait for that
agent's Inspector.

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

### A numeric Chat with a current Owner

The original numeric URL, sidebar entry, Inspector, and signed historical
timeline are unchanged as read surfaces. The current Owner feed appears on
that page only when the signed archive identity and verified current legacy
alias name the same UUID. The feeds keep separate cursors and item identities.
The live feed starts at the latest current-generation inbox entries and uses
its own older cursor, followed by the original history cursor. Owner
unavailability removes live actions without invalidating the readable
historical snapshot.

A new ordinary Node send uses a fresh `node-send-v2` operation key. The
tab journal stores its key and digest until a receipt verifies. Retrying
uses the original text and key. A verified pre-admission rejection releases
only a first attempt. An ambiguous failure leaves the send pending.
