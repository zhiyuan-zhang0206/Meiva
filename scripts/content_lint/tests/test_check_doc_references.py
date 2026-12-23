from __future__ import annotations

from pathlib import Path

import pytest

from base.host.proc import run_bounded
from scripts.audit.analysis.frozen import is_frozen
from scripts.content_lint import check_doc_references
from scripts.content_lint.check_doc_references import check_doc

_NO_COMMANDS: dict[tuple[str, ...], set[str]] = {}
_TEST_NODES = frozenset({"pkg/docs/real.meiva.okf.md"})


def _targets(tmp_path: Path, body: str, *, nodes: frozenset[str] | None = None) -> list[str]:
    doc = tmp_path / "doc.md"
    doc.write_text(body)
    return [message for _lineno, message in check_doc(doc, _NO_COMMANDS, nodes=nodes)]


def test_prose_link_to_a_missing_file_is_reported(tmp_path: Path) -> None:
    assert _targets(tmp_path, "See [the note](missing.md).\n") == ["`missing.md` — no such file"]


def test_link_to_an_existing_file_is_not_reported(tmp_path: Path) -> None:
    (tmp_path / "there.md").write_text("hi")
    assert _targets(tmp_path, "See [the note](there.md).\n") == []


@pytest.mark.parametrize(
    ("shape", "body"),
    [
        ("fenced", "Format:\n\n```\n- [Title](path.md) — what it holds\n```\n"),
    ],
)
def test_a_sample_path_is_not_a_link(shape: str, body: str, tmp_path: Path) -> None:
    assert _targets(tmp_path, body) == [], f"{shape} sample was read as a link"


def test_the_planned_marker_exempts_the_link_it_follows(tmp_path: Path) -> None:
    doc = tmp_path / "doc.md"
    doc.write_text("See [the future module](ops/identity.py) (planned) for detail.\n")
    problems = check_doc(doc, _NO_COMMANDS, skip_flags=True, allow_planned=True)
    assert problems == []


@pytest.mark.parametrize(
    "link",
    [
        "[[gone.meiva.okf.md|the label]]",
    ],
)
def test_a_dangling_wikilink_is_reported_with_or_without_a_label(link: str, tmp_path: Path) -> None:
    target = link[2:-2].split("|", maxsplit=1)[0]
    assert _targets(tmp_path, f"See {link} for detail.\n", nodes=_TEST_NODES) == [
        f"`[[{target}]]` — no such OKF node"
    ]


@pytest.mark.parametrize(
    "link",
    [
        "[[real.meiva.okf.md]]",
    ],
)
def test_a_resolving_wikilink_is_clean(link: str, tmp_path: Path) -> None:
    assert _targets(tmp_path, f"See {link} for detail.\n", nodes=_TEST_NODES) == []


def test_live_cli_options_reject_wrong_command(tmp_path: Path) -> None:
    doc = tmp_path / "doc.md"
    doc.write_text(
        "Use `meiva agents send <id> hello --source user` or `meiva agents timeline 7 --limit 8`.\n"
        "Wrong: `meiva agents ls --source user`.\n"
    )
    assert check_doc(doc, check_doc_references.meiva_flags()) == [
        (2, "`meiva agents ls --source` — no such flag")
    ]


def test_a_subcommand_that_does_not_exist_is_reported(tmp_path: Path) -> None:
    doc = tmp_path / "doc.md"
    doc.write_text(
        'Wrong: `meiva agents spawn "<prompt>" --label x`.\n'
        "Fine: `meiva agents send <id> hello --source user`, `meiva agents ls`.\n"
        "Package order: `base < meiva < agent < gateway`.\n"
    )
    assert check_doc(doc, check_doc_references.meiva_flags()) == [
        (1, "`meiva agents spawn` — no such subcommand")
    ]


def _skill(tmp_path: Path, body: str, *, name: str = "SKILL.md") -> tuple[Path, list[str]]:
    skill_dir = tmp_path / ".agents" / "skills" / "demo"
    skill_dir.mkdir(parents=True, exist_ok=True)
    doc = skill_dir / name
    doc.write_text(body)
    return doc, [m for _l, m in check_doc(doc, _NO_COMMANDS)]


def test_skill_backtick_ref_to_missing_file_is_reported(tmp_path: Path) -> None:
    _doc, problems = _skill(tmp_path, "See `references/gone.md` for the model.\n")
    assert problems == ["`references/gone.md` — no such file (skill references/)"]


def test_skill_backtick_ref_to_existing_file_is_clean(tmp_path: Path) -> None:
    (tmp_path / ".agents" / "skills" / "demo" / "references").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".agents" / "skills" / "demo" / "references" / "there.md").write_text("hi")
    _doc, problems = _skill(tmp_path, "See `references/there.md`.\n")
    assert problems == []


def test_skill_bare_skills_prefix_ref_is_reported(tmp_path: Path) -> None:
    doc = tmp_path / "SKILL.md"
    doc.write_text(".venv/bin/python skills/gmail/reference/feed.py search\n", encoding="utf-8")
    problems = check_doc(doc, {})
    assert any("no top-level skills/" in msg for _, msg in problems)


def test_skill_load_dir_prefix_ref_is_clean(tmp_path: Path) -> None:
    doc = tmp_path / "SKILL.md"
    doc.write_text(
        "$MEIVA_HOME/source/.venv/bin/python $MEIVA_HOME/skills/gmail/reference/feed.py search\n",
        encoding="utf-8",
    )
    assert check_doc(doc, {}) == []


@pytest.mark.parametrize(
    "explicit_docs",
    [
        False,
    ],
)
def test_scan_uses_one_repository_for_docs_and_relative_wikilinks(
    tmp_path: Path, explicit_docs: bool
) -> None:
    for name, target_exists in (("present", True), ("absent", False)):
        repo = tmp_path / name
        guide = repo / "docs" / "area" / "guide.md"
        guide.parent.mkdir(parents=True)
        guide.write_text("See [[../target.meiva.okf.md]].\n")
        if target_exists:
            (repo / "docs" / "target.meiva.okf.md").write_text("Local node.\n")
            other = repo / "other" / "target.meiva.okf.md"
            other.parent.mkdir()
            other.write_text("A second basename forces relative resolution.\n")
        run_bounded(["git", "init", "-q", str(repo)], timeout=10).check_returncode()
        run_bounded(["git", "-C", str(repo), "add", "."], timeout=10).check_returncode()
        assert check_doc_references.main(
            repo=repo, commands={}, docs=[guide] if explicit_docs else None
        ) == (0 if target_exists else 1)


@pytest.mark.parametrize("axis", ["postmortems"])
def test_relocated_history_is_exempt_but_live_docs_still_fail(tmp_path: Path, axis: str) -> None:
    history = tmp_path / "docs" / axis / "record.md"
    history.parent.mkdir(parents=True)
    history.write_text("See [the old implementation](missing.py).\n")
    live = tmp_path / "docs" / "conventions" / "guide.md"
    live.parent.mkdir(parents=True)
    live.write_text("See [the implementation](missing.py).\n")
    run_bounded(["git", "init", "-q", str(tmp_path)], timeout=10).check_returncode()
    run_bounded(["git", "-C", str(tmp_path), "add", "."], timeout=10).check_returncode()
    assert check_doc_references.main(repo=tmp_path, commands={}, docs=[history]) == 0
    assert check_doc_references.main(repo=tmp_path, commands={}, docs=[live]) == 1
    assert is_frozen(history.relative_to(tmp_path).as_posix())
    assert not is_frozen(live.relative_to(tmp_path).as_posix())
