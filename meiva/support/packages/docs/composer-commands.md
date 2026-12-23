# Composer commands

`composer_commands.py` is framework-internal. The claim node expands Composer
text; autocomplete uses the same catalog.
Composition roots supply the active skill reader through `CommandCatalog`.

## Catalog boundary

Ordinary text bypasses catalog discovery. Disabled commands do not read skills or command files. Enabled discovery reads the current skill source and command files on each call. One file that cannot be read is skipped with a warning.

The Host expands a slash message of an external harness when it prepares the input. If
that fails for any other reason, the Agent gets the message as typed and the log has a
warning: a message that cannot be prepared would hold up every message after it.

Ordinary text means a message that does not start with `/`; a slash inside prose
or after leading whitespace is not an invocation. This check belongs before
discovery, so an unavailable skill registry or unreadable command file cannot
break unrelated chat. The pure `expand_command` function retains the same
text rule for callers that already hold a catalog. Command discovery remains
live: caching it would hide installations and file edits from a running process.

The enabled setting is the `agent.commands_enabled` field, read through the
reader the catalog's root hands in (`CommandCatalog.system(..., read_field=...)`).
That reader is built from the root's launch facts: a Meiva Harness agent passes its
slices' `read`, an external harness root a reader over the environment the host
launched it with. No `.env` file is read. An unparsable value fails rather than
defaulting.

## Discovery and names

Discovery merges active skills and command files in override order, with later identical names winning, and returns names sorted. File commands override same-named skills. Names display colon-separated namespaces with dash spelling; imported argument-hint metadata is accepted. Malformed frontmatter is skipped, while missing directories are empty.

Sources, from lowest to highest precedence:

1. Every active skill as a same-named command.
2. `<repo>/meiva_builtins/commands/`, with bare names.
3. `<MEIVA_HOME>/commands/`, with bare names.
4. Each supplied active skill's `commands/`, under that skill's complete namespace.

Skill sources inherit the caller's install-registry gating. The legacy
`<repo>/commands/` directory is ignored. Namespace display follows the skill tree:
`a:item` or `a:b:item`. Matching accepts dotted and underscore spellings;
expansion echoes the caller's spelling.

A command file has optional `description` and `instruction-hint` frontmatter;
`argument-hint` is accepted for Claude Code interoperability. The hint
describes one free-text argument, not parsed positional arguments. A file
without frontmatter uses its entire body. Malformed frontmatter and a file
that cannot be read or is not UTF-8 are logged and skipped, so one bad file does not
remove the other picker entries.

## Expansion inside one message

Expansion is source-neutral and produces one string: known command segments expand in typed order with their own free text, joined by a blank line. Unknown leading names pass through; unknown later slash tokens remain argument text. Every command follows the same chaining rules, including lifecycle commands and repeated commands. Skills expand to load-and-follow instructions rather than copied skill bodies.

One send remains one message. Splitting a chain into separate messages would
allow separate claim turns to answer without the other commands' context or
ordering. The mechanism adds no chain preamble, classification, refusal or
special warning. For example, `/compact` describes replacing context, but the
meaning of a following prompt is left to the agent interpreting those prompts.
The command record carries no per-command chaining policy.

Only a registered slash token at the beginning opens a chain. Later registered
tokens after whitespace open new segments. `/recap check /path/to/file` retains
the path as free text; `/recap/review` is one unknown token. Each invocation
retains the typed name and its following free text. A skill invocation directs
the agent to `meiva.help(meiva.skills.<target>)`, keeping the skill and its references
as the source of truth.

Both human and peer-agent chat pass through this expansion. The envelope owns
sender attribution, so the expansion must not inject a human-specific actor.
The host intercepts the exact user `/compact` command for an external
harness before expansion and runs the resident session's compaction; a chain
that merely contains `/compact` still expands as prompt text.

## Explicit discovery inputs

`CommandCatalog` requires its skill reader and a `CommandEnvironment` that owns
live enabled state and command sources. `CommandCatalog.system(...)` supplies
the caller's field reader and canonical path resolvers without reading either
at construction. Plain text returns before those reads; disabled discovery
returns before skills or source directories are read. Enabled discovery resolves
sources after reading its active skills, so the existing live-install behavior
is retained.

`CommandSources` carries two required paths: built-in commands and unit commands. `command_dirs` walks only those inputs
and the supplied skills; `discover_commands` retains the same precedence and
sorting. Tests bind an independent `CommandInputs` reader and real directories to the
same environment interface, so changing that owner's enabled state remains
observable after catalog construction without changing process-wide settings.
System roots pass the launch-fact reader described above.
