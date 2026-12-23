# Markdown Note Model

## What it is

`base/packages/docs/notes.py` is the single place that turns the text of a `---`-frontmatter markdown
file into a typed `Note`, the model behind the memory indexer. The delimiter scan lives once in
`base/packages/docs/frontmatter.py:_split_frontmatter`, shared by the strict parser
(`parse_frontmatter`, skills/commands) and the lenient typed variant
(`parse_frontmatter_typed`, note pools).

## Contract

- `parse_note(text, rel) -> Note | None` — `None` when the file is not a note
  (no frontmatter, unterminated block, bad YAML, non-dict block). **One bad
  note is skipped, never fatal**: a note pool's contract is that a single
  malformed file must not take down the whole pool.
- `normalize_tags(raw)` — tags are a string list and nothing else: a bare
  string is wrapped, a list keeps only its string elements, anything else is
  `()`.

## Notes

- `Note.rel` is the posix path relative to the pool root, sans extension — the
  stable id of the note. `Note.fm` keeps the raw
  frontmatter dict for callers that read fields the dataclass does not lift.
- This module stays schema-free.
