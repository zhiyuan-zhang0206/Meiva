# To-user panel

The workspace's `to_user.md` is the Markdown document the user reads beside
the agent's messages. Use the panel as an entry point, with links to longer
material in workspace files. Meiva Harness includes panel guidance in the
prompt, using the agent's `to_user_soft_limit_words` setting.

The panel's read path resolves local references and enforces document and
reference size caps. See [the shared context decision](../../../../docs/decisions/frontend/documents/2026-10-15-markdown-context-and-file-references.md)
and [the read limits](../../../../docs/decisions/frontend/documents/2026-10-17-to-user-panel-limits-configurable.md).
