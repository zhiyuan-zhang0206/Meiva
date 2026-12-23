# Memory Pool Scaffold and Validator

## Responsibility

The Vault is a git checkout, with shared notes under `memory/`, which the feature does not write to at runtime. This node
covers the host-side step that creates it and the validator that guards every
commit into it. The feature as a whole — hooks, SDK surface, configuration — is
[meiva_memory](meiva_memory.md)'s to state.

## Host-side scaffolding

**Host-side scaffolding** (`meiva_meta_harness/cli/commands/extensions/memory_setup.py:scaffold(*, machine, facts)`, run by explicit `meiva memory init`): brings up this host's memory pool checkout and lays the feature's `template/` down inside the authoring one — `memory/MEMORY.md` (the index every agent reads), `.githooks/pre-commit` (the character-cap guard) and `.gitattributes` (how the index files merge), then arms `core.hooksPath`. Idempotent and non-destructive; never overwrites existing pool files. Kept out of `agent_runtime.py`, which imports the agent runtime absent from the `meiva` CLI process. Converge and service startup never touch the memory repository.

## Sync between machines

A remote-backed Vault is shared by the built-in [`memory-sync` schedule](../../../../schedules/README.md),
created disabled on every host. The checkout stays on `sync/<machine>`: a fresh `meiva memory
init` starts there and the schedule moves a checkout on `main` to it. The schedule commits local
notes through the commit hook, and the remote's pull request checks gate what reaches `main`. The
template's `.gitattributes` sets `merge=union` for `MEMORY.md` and `index.md`: pointers that two
machines add at the same time both stay, without a conflict. The merge also keeps both versions
of a line that both sides changed; the validator reports the line or pointer that is then there
twice.

## Pool validator

**`python3 validate.py`** (at the Vault root, scanning `memory/`, run by the pre-commit hook): the pool's rules in one place — UTF-8 validity, optional YAML frontmatter restricted to `description`, `verified`, and `stale_after`, checks for optional dates, rejection of legacy HTML attribution comments, inline file-link validation, value-truncation backstop, the `MEMORY.md` index's pointer targets and coverage, orphaned root notes, lines and pointers that an index file holds twice, the note character cap, fact-check probes, and the directory-structure Locality limits (20 files / 20 subdirectories per directory). Exits non-zero on any finding and runs on every commit via `.githooks/pre-commit`.

In a checkout it reads the notes that git tracks, as the index generator does. A draft that
another agent has not staged yet cannot refuse a commit; `--file <note>` checks one before it is
staged. `--skip-repo-links` leaves out links under `/repos/`. The commit hook uses it, because the
code checkout may be missing on this machine or may have changed since the note was written; a
plain run, such as a pull request check that mounts the checkout, still reports them.

## Entry Points

- `meiva_meta_harness/cli/commands/extensions/memory_setup.py` — `scaffold`, the host-side pool bring-up
- `meiva_builtins/features/memory/template/validate.py` — the pool validator (`validate_bundle` checks a whole pool directory and `main` prints its findings; `validate_note` is the single-note check)

Parent: [meiva_memory](meiva_memory.md).


## Provisioning targets and configuration stages

`meiva memory init` calls `scaffold(*, machine, facts)` directly: it takes the
Meiva home and the user's provisioning choice from its flags (`--keep-local`, or
`--remote <git-url>`; it reads no environment and no `.env`) and hands that frozen value
(`MemoryInitFacts`, `meiva_meta_harness/cli/commands/extensions/memory_setup.py`) to the scaffold. The scaffold reads no settings of its own and has no root. It derives the checkout
path from `facts.home` through the foundation path helpers, and every later initialization,
template and hook operation uses that target; the next invocation of the command reads the facts again.

The outer checkout probe retains its logging and Git error-classification
boundary. The actual initialization stage probes that same target again; an
intervening filesystem change is not hidden behind a cached boolean. This is not
an initialization mutex or a concurrency transaction.

Existing and local-only checkouts do not need a remote. A fresh remote operation uses
`facts.memory_remote` (`--remote`); with neither flag given, initialization fails with
`MemoryRemoteMissing` rather than starting an empty pool.

## Vault and optional Git LFS

The authoring clone lives at `$MEIVA_HOME/vault`. Git hooks, remotes, and LFS configuration belong
at those repository roots. The SDK and vector index scan only the `memory/`
subtree, leaving sibling `sources/`, `papers/`, and `repos/` outside recall.

The `meiva_memory` feature and `meiva.memory` SDK keep their names. Optional
memory configuration (`<home>/configs/meiva_memory/config.json`, `meiva/support/packages/memory_config.py`) `lfs_enabled` defaults to `false`; `lfs_url` defaults to
an empty string. When enabled with a nonblank URL, initialization writes a
root `.lfsconfig` with the configured LFS URL and default `.gitattributes`
tracking PDF, PNG, JPG, MP4, ZIP, and Parquet files. LFS is optional for Vaults
that leave the feature disabled.

Source references use Markdown file links in note bodies; YAML `sources` is
forbidden. Absolute link paths resolve from the Vault root, code links under
`/repos/<alias>/` resolve from the checkout at `repos/<alias>` in the Vault, and other relative paths
resolve from the note directory while staying inside Vault. The validator
requires files, rejects protocol targets, and skips links inside code. See
[the memory skill](../skills/SKILL.md#vault-paths-and-source-references).

`repos/` is the pool's own mapping and stays out of its history. To make a repository linkable on a
machine, link its checkout there: `ln -s ~/example-repo "$MEIVA_HOME/vault/repos/example"`. The alias
`meiva` works without a link when the Meiva checkout is at `$MEIVA_HOME/source` or `~/Meiva`.


## Reporting headroom

The pool remains the owner of note and directory caps. Its validator can export a
report-only snapshot with `--budget-report --bundle <vault> --changed <paths...>`;
changed paths are relative to that Vault. Over-limit rows remain measurements and
do not fail this mode. The ordinary validation and commit-hook gates are unchanged.
Pass the snapshot to `meizel check --budget-input <file>` to view pool and source
budgets in one table, without letting the checker discover or execute a live pool.


The scaffold identifies itself as `memory-template`, with explicit filesystem
inventory and effective-limit provenance. It does not represent the independently
maintained live Vault validator or its staged-blob index character budget. Unknown
or incomplete coverage remains visible in the consumer. An unreadable subtree
fails snapshot export visibly instead of silently returning an incomplete inventory.
