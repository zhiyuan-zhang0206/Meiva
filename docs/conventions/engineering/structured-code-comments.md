# Structured code comments

> **Retired:** The `meizel` `[comments]` block-count ratchet and `meizel.comments_baseline.json`
> were retired in PR 4 (`cleanup/pr4-trim-precommit-lints`). Normal explanatory comments and
> docstrings are allowed in source files without baseline tracking. Keep comments concise and
> focused on non-obvious invariants or trade-offs; `meiva:link <repo_relative_path>` pointers
> remain valid documentation references.

## What stays useful

1. **Documentation links (`meiva:link`)**:
   - Python: `# meiva:link <repo_relative_path>`
   - JS/TS: `// meiva:link <repo_relative_path>`
2. **Machine-consumed docstrings**:
   - `@pytest.fixture` function docstrings.
   - Agent-visible SDK help docstrings in non-test modules matching
     `__all_for_meiva__`; see [SDK docstring discipline](../sdk-docstring-discipline.md).
