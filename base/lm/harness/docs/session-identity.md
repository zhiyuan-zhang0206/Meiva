# Harness session identity

Part of [Provider harness](harness.md).

`FileSessionRegistry` writes `agent_id ↔ session_id` (plus cwd, model, resume
count and the harness that wrote it) as soon as the adapter reports the session
started. An agent keeps one record per harness it has used
(`<agent_id>.<harness>.json`): switching harness never removes a record, so
switching back resumes the conversation that harness had, exactly as any other
resume does. Writes are a temp file
plus `Path.replace`, so a reader never sees a half-written record, and a corrupt
document raises instead of silently starting a fresh session under an id that
already has history.

`SessionRecord.harness` is required and names the document the record lives in:
an adapter loads and saves only its own harness's record (`BaseHarnessSession.harness`),
so one provider's transcript is never resumed under another provider's session.

The registry reads only the current layout and shape. While an old-layout
`<agent_id>.json` remains, every read, enumerate and delete refuses with a message
naming the file and stating that old-layout records are converted by the one-time
migration. A record carrying a retired field (`background`, `context_digests`) or any
other unknown key is refused instead of being silently rewritten. A current home has
no `<agent_id>.json` files and carries only the named fields. Any later change to the record's fields needs a migration, never a read
path for the old shape.
