# Publication delivery

`sqlite_store.py` stores publications as assistant message items in the per-agent SQLite
timeline (`timeline_items`). Every function takes the connection of the caller's already-open
write transaction (`AGENT_DB.write(path, ...)`); it opens no connection and checks no authority.

- `preview.py` owns the unread-notification preview: Markdown markers and link targets go,
  whitespace collapses, and the result is cut to `PREVIEW_LIMIT` with an ellipsis. The caller
  first strips the visibility prefix with `base.agents.messages.reply_intent`.
- `latest_publication_id` and `latest_publication_seq` read the sequence of the newest
  user-facing assistant message; the latter is the host chat view's unread mark (a publication
  past the seen sequence). `timeline_head_seq` is the newest timeline item's sequence of any kind
  and bounds AdvanceSeen. Read state stores `seen_seq`, not a publication id.
- An append raises `PublicationIdExhaustedError` before any write when the newest item sequence
  reaches `MAX_PUBLICATION_ID`.

The chat view advances `seen_seq` to the newest timeline sequence the user read at the tail,
whatever its kind, so hidden work and notices after the last visible reply never keep a chat
unread.
Each explicit manual mark increments its revision. A clear applies only to the
revision the client observed, even when two marks share the same seen sequence.
Visibility commands set the current hide choice. Chat view writes return the
resulting state.
