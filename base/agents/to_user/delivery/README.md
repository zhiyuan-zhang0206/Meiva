# Publication delivery

`sqlite_store.py` is the per-agent SQLite `agent_publications` ledger. Every function takes the
connection of the caller's already-open write transaction (`base.db.sqlite.write.write_transaction`);
it opens no connection and checks no authority.

- Row classes: reference (`runtime_source_key` bytes(32), no content, mode naive/prefix) and inline
  (content, mode naive; written by `append_inline_publication` from `attached_publications.py` and
  `external_mcp_bridge.py`). Modes are `naive` and `prefix`; a stored `sdk` mode fails the reader.
- Quotes can address a publication by business key or canonical decimal ID when it has an inline
  body or a runtime reference.
- `inline.py` resolves explicitly displayed text for the current MCP timeline, unread sequence,
  and last-message lookup. Stored display text retains its original form.
- `timeline_row.py` owns `agent_timeline_row`, one stored per-agent sequence allocated with every
  inbox row, publication and CLI turn. Each publication gets a row in the same transaction
  (`publication`, `reply`, or `cli_turn`); replays keep their original sequence.
- `latest_publication_id` is the real `MAX(id)` for publication identity and id exhaustion.
  `latest_publication_seq` is the newest publication event's stored sequence: the AdvanceSeen
  bound and the host chat view's unread mark (a publication past the seen sequence), whichever
  turn or background reply wrote it. Read state stores `seen_seq`, not a publication id.
- An append raises `PublicationIdExhaustedError` before any write when `latest_publication_id`
  reaches `MAX_PUBLICATION_ID`.
