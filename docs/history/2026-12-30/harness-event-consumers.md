# Remove harness events with no production readers

The managed Host and the attached Bridge make turn decisions from attributed
boundaries and provider records. Both already use the interrupted flag on turn
completion. The native harness emits its own JSONL events, and the Bridge sends
only events it constructs from records. Accepting additional tags in those
decoders gave unused adapter notifications a wire contract without a producer
on either wire.

Remove those tags and the adapter output paths that fed them. Keep Claude's
task-notification wait in its own background-work tracking because the Host uses
that state to keep the CLI resident. Antigravity still tracks deadlines for
detached timer replies. Its foreground silence floor had no caller outside
the getter chain and its tests.
