# Publication delivery

`sqlite_store.py` is the per-agent SQLite `agent_publications` ledger. Every function takes the
connection of the caller's already-open write transaction (`base.db.sqlite.write.write_transaction`);
it opens no connection and checks no authority.

- Row classes: reference (`runtime_source_key` bytes(32), no content, mode naive/prefix), inline
  (content; import only), absent (neither; import only, keeps its id). Modes are `naive` and
  `prefix`; nothing writes inline content any more, and a stored `sdk` mode fails the reader.
- Quotes can address a publication by business key or canonical decimal ID when it has an inline
  body or a runtime reference. An imported placeholder without either field supplies no body.
- `inline.py` resolves explicitly displayed text for the current MCP timeline, unread sequence,
  and last-message lookup. Stored display text retains its original form.
- `latest_publication_id` is the real `MAX(id)` over all classes: the AdvanceSeen and import bound,
  and the host chat view's unread mark (a publication past the seen position), whichever turn or
  background reply wrote it.
- `import_publications` keeps legacy ids. The whole batch is prechecked (strict runtime types,
  valid UTC offset, `PublishMessage` content and suggestion rules, id range `1..2**63-1`, id and key
  conflicts inside the batch and the database) before any write, so a conflict or data error writes
  nothing and moves no sequence. A real SQL failure propagates unchanged and must leave the caller's
  write transaction, which rolls back as a whole; never catch it inside that transaction and commit.
- The Postgres maximum id imports; later appends raise `PublicationIdExhaustedError` before any write.
