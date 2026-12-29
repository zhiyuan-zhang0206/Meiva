# Package primitives

The package primitives cover documentation parsing, package installation
and the shared text-length budget. Its component nodes describe the current
contracts and implementation.

`composer_commands.py` owns the composer `/name` commands: where their files live, the
merged and sorted catalog, and how a message expands. The skill scan reads
`~/.meiva/skills/` (the built-in skills the Host copied there and the user's own) and any
project-local provider roots through `skills/skill_tree.py` (which hands each root's entries to `skills/tree_builder.py`), while every command-discovery
function takes the `Skill` list (`skills/tree.py`) as an argument and `CommandCatalog` binds
one source of it (`meiva.skills.names`
in the agent host). The agent's claim node receives the catalog through
`MeivaContext.commands`.

Expansion preserves the typed command order and adds no chain policy or actor
framing. Explicit command files override a same-named skill command. Catalog
names use dash/colon spelling; matching also accepts legacy underscore/dot
spelling, while the expansion echoes the spelling supplied by the caller.
Only a registered command at a command boundary begins another segment; paths,
mid-sentence names and an unrecognized `/recap/review` token are ordinary text.

## Documented components

- [Composer commands](composer-commands.md) — Composer command discovery and expansion.
- [Text length budgets](text-budget.md) — Text-length budgets: CJK-aware measurement and the soft/hard verdict.
