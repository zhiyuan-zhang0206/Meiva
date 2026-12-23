"""The pool's index rebuild and the validator that guards its commits."""

from __future__ import annotations

import shutil
from pathlib import Path

from base.host.proc import run_bounded
from meiva_builtins.features.memory import pool_ops
from meiva_builtins.features.memory.template import validate

_TEMPLATE = Path(__file__).resolve().parents[1] / "template"

_NOTE = "---\ndescription: Retries above three hurt\n---\n# Retry rule\n\nBody.\n"


def test_a_new_root_note_passes_the_pool_validator_after_the_rebuild(tmp_path: Path) -> None:
    """Nothing maintains `MEMORY.md` pointers as notes are written with `meiva.files`: the
    consolidation rebuild adds the root note's pointer and the directory's, so the pool
    validator (the pre-commit hook's check) passes on what is committed."""
    pool = tmp_path / "vault" / "memory"
    pool.mkdir(parents=True)
    _ = run_bounded(["git", "init", "-q", str(pool)], timeout=60)
    shutil.copy(_TEMPLATE / "memory" / "MEMORY.md", pool / "MEMORY.md")
    (pool / "rule.md").write_text(_NOTE)
    (pool / "topics").mkdir()
    (pool / "topics" / "retry.md").write_text(_NOTE.replace("Retry rule", "Topic rule"))
    pool_ops.stage(pool)
    assert validate.validate_bundle(pool.parent)[0] != []  # the new notes are orphans until indexed

    pool_ops.regenerate_indexes(pool)
    pool_ops.stage(pool)

    memory_index = (pool / "MEMORY.md").read_text()
    assert "## Setup (keep current, do not drop)" in memory_index
    assert "- [rule](rule.md) — Retries above three hurt" in memory_index
    assert "- [topics/](topics/index.md) — 1 notes" in memory_index
    findings, checked = validate.validate_bundle(pool.parent)
    assert findings == []
    assert checked > 0
