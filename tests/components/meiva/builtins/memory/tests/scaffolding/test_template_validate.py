import os
import shutil
import sys
from pathlib import Path

import pytest

from base.host.proc import run_bounded
from meiva_builtins.features.memory.template import validate


def w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_fact_checks_run_only_whitelisted_commands(tmp_path: Path) -> None:
    w(
        tmp_path,
        "fc.md",
        "<!-- fact-check: test -d /nonexistent_x -->\n<!-- fact-check: ! test -d / -->\n<!-- fact-check: rm -rf x -->\n<!-- fact-check: test -d / -->\n",
    )
    assert sorted(validate.validate_factchecks(tmp_path)) == [
        "fc.md: fact-check FAILED: !test -d /",
        "fc.md: fact-check FAILED: test -d /nonexistent_x",
        "fc.md: fact-check command not whitelisted: 'rm -rf x' (allowed: ['git', 'ls', 'test'])",
    ]


def test_inline_sources_resolve_files_and_skip_code(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    note = vault / "memory" / "ops" / "note.md"
    note.parent.mkdir(parents=True)
    evidence = vault / "sources" / "ruling.jsonl"
    evidence.parent.mkdir()
    evidence.write_text("{}")
    sibling = note.with_name("sibling.md")
    sibling.write_text("# Evidence")
    text = (
        "# Rule\n[Evidence](/sources/ruling.jsonl#L1)\n"
        "[Sibling](./sibling.md)\n`[ignored](https://example.com)`\n"
        "```md\n[ignored](repo:bad)\n```\n"
    )
    note.write_text(text)
    assert validate.body_links(text) == [(2, "/sources/ruling.jsonl#L1"), (3, "./sibling.md")]
    assert validate.validate_file(note, vault=vault) == []
    assert validate.resolve_link(note, vault, "/sources/ruling.jsonl") == (evidence, vault)
    for target, reason in [
        ("/sources", "not_a_file"),
        ("/missing", "missing_path"),
        ("../../../escape", "malformed_source"),
        ("env:HOME", "malformed_source"),
    ]:
        with pytest.raises(ValueError, match=reason):
            validate.resolve_link(note, vault, target)
    repo = tmp_path / "code"
    repo.mkdir()
    code = repo / "mod.py"
    code.write_text("x=1")
    assert validate.resolve_link(note, vault, "/repos/meiva/mod.py", {"meiva": repo}) == (
        code,
        repo,
    )
    with pytest.raises(ValueError, match="malformed_source"):
        validate.resolve_link(note, vault, "/repos/meiva/../outside", {"meiva": repo})


def _git(checkout: Path, *args: str) -> None:
    assert run_bounded(["git", "-C", str(checkout), *args], timeout=60).returncode == 0


def _pool(tmp_path: Path, files: dict[str, str]) -> Path:
    """A checkout whose `files`, relative to `memory/`, are staged."""
    for name, text in files.items():
        w(tmp_path / "memory", name, text)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    return tmp_path


_INDEXED = {
    "MEMORY.md": "- [ops/](ops/index.md) — notes\n",
    "ops/index.md": "* [a](a.md)\n* [b](b.md)\n",
    "ops/a.md": "a\n",
    "ops/b.md": "b\n",
}


def test_an_index_line_or_pointer_that_a_merge_left_twice_is_reported(tmp_path: Path) -> None:
    index = (
        "---\ndescription: d\n---\n# ops\n\n"
        "* [a [old]](a.md) - what it holds\n"
        "* [b](b.md) - see [a](a.md)\n"
        "* [a](a.md) - what it holds now\n"
        "* [b](b.md) - see [a](a.md)\n"
        "```\nsame\nsame\n```\n---\n## ops\n---\n## ops\n"
    )
    memory = "Shared by all.\n\nShared by all.\n" + _INDEXED["MEMORY.md"]
    pool = _pool(tmp_path, {**_INDEXED, "MEMORY.md": memory, "ops/index.md": index})
    assert validate.validate_bundle(pool)[0] == [
        "MEMORY.md: duplicate line (lines 1 and 3): Shared by all.",
        "ops/index.md: duplicate line (lines 7 and 9): * [b](b.md) - see [a](a.md)",
        "ops/index.md: duplicate pointer a.md (lines 6 and 8)",
        "ops/index.md: duplicate pointer b.md (lines 7 and 9)",
    ]


def test_an_unstaged_draft_does_not_refuse_the_pool(tmp_path: Path) -> None:
    pool = _pool(tmp_path, _INDEXED)
    draft = "[gone](gone.md)\n"
    w(pool / "memory", "draft.md", draft)
    for number in range(21):
        w(pool / "memory", f"ops/draft{number}/n.md", draft)
    assert validate.validate_bundle(pool) == ([], 4)

    found = ["draft.md: Line 1: missing_path: gone.md"]
    assert validate.validate_notes([pool / "memory" / "draft.md"], pool) == (found, 1)
    _git(pool, "add", "memory/draft.md")
    orphan = "orphan note (no pointer in MEMORY.md): draft.md"
    assert validate.validate_bundle(pool) == ([orphan, *found], 5)


@pytest.mark.parametrize(("size", "accepted"), [(8000, True), (8001, False)])
def test_the_commit_hook_counts_the_staged_characters(
    tmp_path: Path, size: int, *, accepted: bool
) -> None:
    pool = _pool(tmp_path, {**_INDEXED, "ops/a.md": "\u5b57" * size})
    template = Path(validate.__file__).parent
    _ = shutil.copytree(template / ".githooks", pool / ".githooks")
    _ = shutil.copy(template / "validate.py", pool)
    w(pool / "memory", "ops/a.md", "edited after staging")
    path = os.pathsep.join((str(Path(sys.executable).parent), os.environ["PATH"]))
    result = run_bounded(
        [str(pool / ".githooks" / "pre-commit")],
        cwd=pool,
        env={"PATH": path, "HOME": str(tmp_path), "LC_ALL": "C"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (result.returncode == 0) is accepted, result.stderr
    assert ("ops/a.md is 8001 chars, over the 8000 cap" in result.stderr) is not accepted
