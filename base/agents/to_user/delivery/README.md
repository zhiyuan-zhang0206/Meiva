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
- `latest_publication_id` is the real `MAX(id)`: the AdvanceSeen bound and the host chat view's
  unread mark (a publication past the seen position), whichever turn or background reply wrote it.
- An append raises `PublicationIdExhaustedError` before any write when `latest_publication_id`
  reaches `MAX_PUBLICATION_ID`.
