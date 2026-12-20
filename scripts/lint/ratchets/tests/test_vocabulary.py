# meiva:note
# Locks `scripts/lint/ratchets/vocabulary.py`: retired names may only shrink.
# meiva:link docs/conventions/architecture/vocabulary.md

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from scripts.lint.ratchets import count_ratchet as _ratchet
from scripts.lint.ratchets import vocabulary as _lint

_EMPTY: dict[str, dict[str, int]] = {term: {} for term in _lint.TERMS}


def _git(root: Path, *args: str) -> None:
    _ = subprocess.run(  # noqa: S603 — fixed test commands, never external input.
        ["git", *args], cwd=root, check=True, capture_output=True
    )


def _repo(tmp_path: Path, files: dict[str, str], baseline: dict[str, dict[str, int]]) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "lint@example.invalid")
    _git(tmp_path, "config", "user.name", "lint")
    for path, text in {**files, _lint.RATCHET.baseline: json.dumps(baseline)}.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        _ = target.write_text(text, encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def test_every_spelling_of_a_term_is_one_term() -> None:
    source = (
        "local_node = self._local_node\n"
        "class LocalNode: ...\n"
        "LOCAL_NODE = 'local-node'\n"
        "# the local nodes\n"
    )
    assert dict(_lint.count_terms("svc/a.py", source)) == {"local_node": 6}


def test_overlapping_terms_count_once_leftmost_then_longest() -> None:
    source = "MEIVA_MACHINE_NAME\nmachine_name\nMachineIdentityReader\nhost_node_name\n"
    assert dict(_lint.count_terms("svc/a.py", source)) == {
        "meiva_machine": 1,
        "machine_name": 1,
        "machine": 1,
        "host_node": 1,
    }


def test_other_meanings_of_the_words_are_not_counted() -> None:
    source = (
        "for node in ast.walk(tree): nodes.append(node)\n"
        "node_modules = 'node'\n"
        "machinery, machine-readable output, a StateMachine, platform.machine()\n"
        "native_process = 'provider-native'\n"
    )
    assert dict(_lint.count_terms("svc/a.py", source)) == {}


def test_a_term_is_not_counted_where_its_words_mean_something_else() -> None:
    assert dict(_lint.count_terms("meiva_harness/agent/graph/x.py", "node_name = 'llm'\n")) == {}
    assert dict(_lint.count_terms("cli/x.py", "node_name = 'main-mini'\n")) == {"node_name": 1}
    assert set(_lint.OTHER_SENSES) <= set(_lint.TERMS)


def test_tests_plans_and_the_lint_itself_are_not_governed() -> None:
    assert not _lint.governed("scripts/lint/ratchets/vocabulary.py")
    assert not _lint.governed("future/plan.py")
    assert not _lint.governed("meiva_meta_harness/cli/tests/helpers.py")
    assert not _lint.governed("ui/web/node.ts")
    assert _lint.governed("meiva_meta_harness/cli/database/host_node.py")


def test_a_new_use_fails(tmp_path: Path) -> None:
    root = _repo(tmp_path, {"svc/a.py": "x = 1\n"}, _EMPTY)
    _ = (root / "svc/a.py").write_text("peer_node = 1\n", encoding="utf-8")
    assert _lint.main([], repo_root=root, base_ref="HEAD") == 1
    assert _lint.main(["--write-baseline"], repo_root=root, base_ref="HEAD") == 1


def test_a_use_may_move_into_a_file_that_already_has_one(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {"svc/a.py": "local_node = 1\n", "svc/b.py": "local_node = 2\n"},
        {**_EMPTY, "local_node": {"svc/a.py": 1, "svc/b.py": 1}},
    )
    _ = (root / "svc/a.py").write_text("x = 1\n", encoding="utf-8")
    _ = (root / "svc/b.py").write_text("local_node = 2\nlocal_node = 1\n", encoding="utf-8")
    assert _lint.main([], repo_root=root, base_ref="HEAD") == 0


def test_a_removed_use_passes_without_touching_the_baseline(tmp_path: Path) -> None:
    root = _repo(
        tmp_path, {"svc/a.py": "local_node = 1\n"}, {**_EMPTY, "local_node": {"svc/a.py": 1}}
    )
    _ = (root / "svc/a.py").write_text("x = 1\n", encoding="utf-8")
    assert _lint.main([], repo_root=root, base_ref="HEAD") == 0


def test_a_term_new_to_the_baseline_is_frozen_at_its_first_count(tmp_path: Path) -> None:
    older = {term: sites for term, sites in _EMPTY.items() if term != "node_role"}
    root = _repo(tmp_path, {"svc/a.py": "node_role = 1\n"}, older)
    assert _lint.main(["--write-baseline"], repo_root=root, base_ref="HEAD") == 0


def test_the_repository_baseline_matches_the_tree() -> None:
    measured = _ratchet.measure(_lint.RATCHET, _lint.REPO_ROOT)
    baseline = _ratchet.parse_baseline(
        _lint.RATCHET,
        (_lint.REPO_ROOT / _lint.RATCHET.baseline).read_text(encoding="utf-8"),
        _lint.RATCHET.baseline,
    )
    assert _ratchet.tree_problems(_lint.RATCHET, measured, baseline) == []
