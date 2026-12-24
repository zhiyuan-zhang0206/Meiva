# To-user panel

The workspace's `to_user.md` is the Markdown document the user reads beside
the agent's messages. Use the panel as an entry point, with links to longer
material in workspace files. Every Agent is told how to keep it, and
`to_do_better.md` beside it for its own lessons, by the
[standing context](../../../../meiva_meta_harness/docs/agents/harness/recall.md).

The panel's read path resolves local references and enforces document and
reference size caps. See [the shared context decision](../../../../docs/decisions/frontend/documents/2026-10-15-markdown-context-and-file-references.md)
and [the read limits](../../../../docs/decisions/frontend/documents/2026-10-17-to-user-panel-limits-configurable.md).
