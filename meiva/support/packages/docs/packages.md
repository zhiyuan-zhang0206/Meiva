# Package primitives

`base/packages/` owns documentation parsing, package installation, MCP configuration, the memory configuration image
and the shared text-length budget primitive. Its component nodes describe the current
contracts and implementation.

`memory_config.py` owns the schema of the memory feature's one config image,
`<home>/configs/meiva_memory/config.json`; `read_memory_config` reads it directly (a
missing file is the default, an invalid one raises) and no process writes it.

`mcp_config.py` and `mcp_enabled.py` own MCP server definitions (built-in and machine
layers) and the per-host enable overlay.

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
