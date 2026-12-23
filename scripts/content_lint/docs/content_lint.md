# scripts/content_lint/ — Document and Content Lints

Document, content, and schema/format tripwires, mostly invoked by
`.pre-commit-config.yaml` and CI. Code/AST/Python-convention lints are a
separate group, including the shared CLI-contract note for explicit-target
lints: [scripts/lint/ — Code and AST Safety Lints](../../lint/docs/lint.md).

## The linters

- `lint_no_tailnet.py` — bans 100.64.0.0/10 host literals; allows CIDR, frozen `docs/decisions/`, and `# tailnet-ip-ok:` test lines. Pre-commit + `repo-language` CI.
- `lint_no_cjk.py` — repo-wide whole-repo scan (git ls-files) banning raw CJK everywhere; there are no locale trees and no exemption.
- `lint_sqlite_schema.py` — keeps production Python DDL in `meiva_meta_harness/storage/schemas/` and `user_version` statements in `base/db/sqlite/schema.py`. Test code may create probe tables and seed mismatched versions. Pre-push and CI.
- `meizel.lint_common` (the installed checker) — target resolution, UTF-8 reads, and `file:line` output shared by `lint_no_cjk.py` and `lint_no_tailnet.py`, over the `SourceTree` each script's entry builds ([`meizel/checkout.source_tree`](https://github.com/zhiyuan-zhang0206/meizel/blob/main/meizel/checkout.source_tree)); the tracked-file listing is [`meizel/checkout.tracked_files`](https://github.com/zhiyuan-zhang0206/meizel/blob/main/meizel/checkout.tracked_files).
- `lint_skill_descriptions.py` (rules and contracts: [SKILL.md description gates — scan, length and identity](lint-skill-descriptions.md)) — skill frontmatter guard. The agent-visible docstring guard (`agent_docstrings.py`) lives in [scripts/lint/](../../lint/docs/lint.md) instead — a code-convention lint, not a content one.
- `check_doc_references.py` — validates every CLI flag in the docs against the argparse tree and `scripts/*.sh` case branches, plus relative markdown links and wikilink targets; runs on pre-commit commits that touch docs or its inputs (`pass_filenames: false`, the whole doc set), and in the always-on `doc-lints` CI job (the classify-independent doc-lint family, so docs-only PRs are covered). `docs/decisions/` is exempt entirely; `future/` only skips flag checks.

The `check_doc_references.main(repo=...)` entry uses the selected checkout for
tracked documents, shell flags, the OKF node universe, relative wikilinks and
skill-reference boundaries. Its command options come from the loaded CLI unless
the caller supplies an explicit `commands` map. Each scan reads a fresh node
universe so another checkout or an updated Git index cannot reuse stale nodes.

Document scans retain the selected checkout's lexical path when making it absolute.
Resolving symlinks would detach explicit documents from an aliased checkout and
would erase the `.agents` path that identifies skill reference checks.

## CLI contract

The explicit-target CLI contract these lints share with `scripts/lint/`'s
suite (no-args default scope, hard-error on an unresolvable target,
out-of-repo targets scan under their absolute path) is documented once:
[scripts/lint/ — Code and AST Safety Lints](../../lint/docs/lint.md).

`lint_no_cjk.py` and `lint_no_tailnet.py` also expose `main(argv, *, repo_root)`
for callers scanning an explicitly chosen repository. Without `repo_root`, both
use their own checkout, including standalone CLI invocation. The public entry
owns target validation, default Git-index scope, exclusions, diagnostics, and
exit status; file-scanning algorithms remain private.

Parent: [scripts](../../docs/scripts.md).
