# MMH input composer

The input composer supplies the conversation input that belongs to Meiva
Meta-Harness. It owns the text of human chat and system notes, the startup
guidelines and standing notes, project and preloaded skills, skill recall,
attachment notices, visibility corrections, and harness handoffs.

`compose.py` frames the inbox for both consumers using the shared envelope.
The built-in graph adds the resulting messages to its checkpoint. The provider
adapter serializes them as text and supplies the provider's native image blocks.
A profile selects the file-reading instructions and the built-in execute-code
timeout note. A new session with no prior history receives standing context
with its first input. A provider compaction opens the next context window and
triggers another delivery. An existing session resume keeps its current window.
See [the harness contract](../../base/agents/docs/harness/harness.md).
