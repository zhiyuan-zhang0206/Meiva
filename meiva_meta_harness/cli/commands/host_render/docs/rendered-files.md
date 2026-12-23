# Rendered files

The rendered-file writer materializes repository-owned extension materializations and skill copies. Each write records the sha256 of what the writer
put there (`provisioning-hashes.json`, `rendered-hashes.json` or the extension
registry). A destination whose current hash differs from that record changed
outside the writer, and the renderer decides what to do from **who owns the
surface**, named by `on_local_edit` in `rendered_file.write_rendered_guarded`
(`meiva_meta_harness/cli/commands/host_render/rendered_file.py`):

- `preserve` — a surface a person may own. The renderer keeps the local content,
  prints the warning and emits `converge_file_preserved`; the recorded hash stays
  untouched, so the warning repeats on every render until the file is removed.
- `overwrite` — a repository-owned surface. The writer restores the rendered
  content, emits `converge_file_overwritten`, and the record follows the restore.

A repository-owned surface is `overwrite` by the same rule as the 2026-10-03
built-in schedule resync
(`docs/decisions/agents/scheduling/2026-10-03-builtin-schedules-resync-from-repo.md`):
a copy derived from the repository is restored from the repository, and a differing
copy is replaced and reported.

Every write is atomic and owner-only from creation (`write_text_atomic`): a reader that watches the file never sees a torn render, and a config that carries a bearer is never exposed through the process umask. There is no caller-supplied writer.

Both outcomes are telemetry events, never only writer output: a preserved file that only the
writer output mentions can stay frozen across rollouts, and a rename can leave a
rendered file differing from its record, so every pass preserves it and retired rules
keep evaluating while nothing says so.

Parent: [CLI Command Modules](../../docs/commands.md).
