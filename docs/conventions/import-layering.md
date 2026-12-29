# Import layering

Which top-level package may import which, how that is enforced, and what the enforcement does
not see. Read before adding an import that points "up", and when `meizel check` refuses one.

**Source of truth.** The root `meizel.toml` (`[uses]`, and the recorded `[debt]` of the
directories). This page says what the declarations mean; where the two differ, the manifests win.
How the rule works: [the checker](https://github.com/zhiyuan-zhang0206/meizel/blob/main/meizel/docs/checker/checker.md). Direction between
modules of one package (`base.x` against `base.y`) is the manifest of that package.

## Application boundaries

`mmhr` and `meiva_harness` are peer applications with separate
storage owners. The Multi-Harness Runtime owns Host orchestration, external harness
adapters, projections and user surfaces. Meiva Harness owns the built-in
agent loop, provider bindings and checkpoint storage. The Host launches Meiva
Harness as a subprocess and exchanges typed JSONL on its pipes.

MMHR and repository tooling depend on shared `base` services. The Meiva Harness
uses `meiva` for Agent Code Mode and live SDK documentation, along with built-in
assets and shared `base` leaves. Shared contracts such as the launch specification, JSONL
frames and model metadata live in `base/api_contracts/harness/`. Host and
harness SQLite schemas live beside their owners. The root manifests enforce
the two application import directions.

## Recorded debt

Legacy locality violations (such as test-only patches or remaining cross-package test edges) are not
exemptions: each fact is a recorded debt in the manifest of the directory that owns it, counted per
source and target, so a new violation fails `meizel check` and the recorded ones can only shrink. All
`cycle-edge` debts across the repository have been eliminated (`0` remaining). `python -m meizel debt`
shows what is left. See [recorded debt](https://github.com/zhiyuan-zhang0206/meizel/blob/main/meizel/docs/checker/debt/debt.md).

## Repository tooling

`scripts/`, `tests/` and `schedules/` have their own root roles.
Cross-application integration tests live under `tests/integration/` and use
the same process or SDK entry points as production callers.

## What the check sees

- Every `import` in first-party Python, function-local ones included, and the other dependency
  forms the checker derives (fixture requests, object-form patches, declared loads). A string-form
  `importlib.import_module(...)` is a restricted form, not an invisible one.
- Test files, like everything else: a package's own `tests/` directory is a child of the package and
  its edges are declared like any other.
- A name with a leading underscore is private to its file, and a directory's `exports` say which
  children may be entered from outside.

### Shared dependency evidence

`scripts/structure/imports/facts.py` owns direct dependency facts for tooling,
using normalized import clauses and `placement.ModuleIndex` for exact checkout
resolution. Absolute and relative imports, local imports and aliases use the
same resolver. A missing first-party module remains an explicit unknown; it
cannot silently become an existing parent package. `from pkg import symbol`
depends on the package door unless the named submodule exists. Following that
door's own imports belongs to a consumer's dependency closure.

The collector also recognizes literal dynamic imports, imported `unittest.mock.patch`
string targets, bounded literal pytest
string parameters and f-strings, actual Python `-m`/`-c` launches, and literal
paths anchored by `Path(__file__)` inside the checkout. Lexical bindings
prevent an unrelated parameter or comprehension target from shadowing another
scope's import or path. Patch target facts retain their callee, so ownership may
prune patch-only subjects while runtime impact keeps the import dependency.
`patch.dict` and `patch.multiple` object forms do not invoke the string importer.
The collector proves standard-library mappings and explicit module imports through
lexical bindings; a `from` submodule target also requires a namespace or inert
package door. Imported symbols that could be strings, rebound attributes and opaque
targets retain diagnostics. Existing static imports of object targets remain edges.
It does not execute Python, infer arbitrary builders or prove runtime branch
coverage. Resource facts describe possible referenced paths; directory facts
give a conservative subtree, not proof that every child was read. Known paths
remain facts when the target is absent, including negative existence checks.
Unsupported recognized import and execution inputs retain their source location,
kind and reason in `Evidence.unknown`.
Recognized `Path` or `open` reads whose repository or external anchor cannot be
proved also retain an unknown, rather than treating a relative working-directory
path as repository-rooted. Source embedded in Python `-c` uses the same collector;
it has no implicit relative-import package or source-file resource anchor.
The lexical fact pass also identifies recognized launchers. Source with none
skips the second execution-input pass; launcher-bearing source retains the full
execution grammar and its unknown diagnostics. Within one execution-input query,
a transparent helper declaration and lexical parent share one shape analysis
and reuse the body scope already constructed by the visitor. Each caller still
resolves its own source argument and unknown independently; no helper or scope
cache survives the query or crosses source files.

These facts are separate from meizel's: they serve test selection and the tests-location proof, not the layering.
CI reverse impact follows unpruned runtime dependencies; test ownership remains
a separate query with its existing legacy subject policy. In particular, fixture
execution dependencies do not automatically define a test's business owner.
The pure declarative reader in `imports/fixture_scopes.py` is shared by the
pytest plugin and CI; their execution and selection policies remain separate.

## When an import is refused

A primitive that both sides need moves down to the lowest layer both may import, usually `base`,
and both import it from there (a data-plane path, a listener probe or a URL validator that a daemon
and `cli` both need lives in `base`). Recording the edge as debt is for an existing violation that
cannot be fixed in this change, never the way out of a new one; see the
[contributing guide](../contributing.md#locality-gate-meizel).
