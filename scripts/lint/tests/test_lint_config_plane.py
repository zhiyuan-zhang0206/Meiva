# meiva:note
# Locks `scripts/lint/config_plane.py`: readers of the retired configuration plane only shrink.
# meiva:link docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from scripts.lint import config_plane as _lint
from scripts.lint.ratchets import count_ratchet as _ratchet

_EMPTY: dict[str, dict[str, int]] = {kind: {} for kind in _lint.KINDS}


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


def _commit_all(root: Path) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "change")


def test_each_kind_of_reader_is_counted() -> None:
    source = (
        "import base.config\n"
        "from base.config import settings\n"
        "from base import config\n"
        "from dotenv import dotenv_values\n"
        "env = boot_process_environment(home)\n"
        "boot = ConfigBoot()\n"
        "x = GeneralSettings.from_environment(env)\n"
        "y = Credentials.from_environment(env)\n"
        'p = Path(home) / ".env"\n'
        'q = Path(".env")\n'
        'r = f"{home}/.env"\n'
        's = open(home / ".env")\n'
    )
    assert dict(_lint.findings_in_source(source)) == {
        "base-config-import": 3,
        "dotenv-library": 1,
        "env-file-boot": 2,
        "env-file-read": 4,
        "settings-from-environment": 1,
    }


def test_path_methods_and_indirect_env_names_are_counted() -> None:
    source = (
        'p = Path(home).joinpath(".env")\n'
        'q = Path(home).with_name(".env")\n'
        'name = ".env"\n'
        "r = home / name\n"
        's = PurePosixPath(home, ".env")\n'
        "t = join(home, name)\n"
    )
    assert dict(_lint.findings_in_source(source)) == {"env-file-read": 5}


def test_the_package_itself_tests_and_plans_are_not_governed() -> None:
    assert not _lint.governed("base/config/_lite.py")
    assert not _lint.governed("future/plan.py")
    assert not _lint.governed("cli/tests/helpers.py")
    assert not _lint.governed("cli/test_x.py")
    assert not _lint.governed("conftest.py")
    assert _lint.governed("cli/database/runtime.py")


def test_a_tree_matching_its_baseline_passes(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {"svc/a.py": "from base.config import settings\n"},
        {**_EMPTY, "base-config-import": {"svc/a.py": 1}},
    )
    assert _lint.main([], repo_root=root, base_ref="HEAD") == 0


def test_a_new_reader_fails(tmp_path: Path) -> None:
    root = _repo(tmp_path, {"svc/a.py": "x = 1\n"}, _EMPTY)
    _ = (root / "svc/a.py").write_text("env = load_meiva_env(e, home=h)\n", encoding="utf-8")
    _commit_all(root)
    assert _lint.main([], repo_root=root, base_ref="HEAD~1") == 1


def test_a_shrink_passes_without_touching_the_baseline(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {"svc/a.py": "import base.config\n"},
        {**_EMPTY, "base-config-import": {"svc/a.py": 1}},
    )
    _ = (root / "svc/a.py").write_text("x = 1\n", encoding="utf-8")
    assert _lint.main([], repo_root=root, base_ref="HEAD") == 0
    assert _lint.main(["--write-baseline"], repo_root=root, base_ref="HEAD") == 0
    recorded = _ratchet.parse_baseline(
        _lint.RATCHET, (root / _lint.RATCHET.baseline).read_text(encoding="utf-8"), "test"
    )
    assert recorded["base-config-import"] == {}


def test_rewriting_the_baseline_cannot_admit_growth(tmp_path: Path) -> None:
    root = _repo(tmp_path, {"svc/a.py": "x = 1\n"}, _EMPTY)
    _ = (root / "svc/b.py").write_text("import base.config\n", encoding="utf-8")
    assert _lint.main(["--write-baseline"], repo_root=root, base_ref="HEAD") == 1


def test_a_moved_reader_keeps_the_total(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {"svc/a.py": "import base.config\n"},
        {**_EMPTY, "base-config-import": {"svc/a.py": 1}},
    )
    _git(root, "mv", "svc/a.py", "svc/b.py")
    assert _lint.main(["--write-baseline"], repo_root=root, base_ref="HEAD") == 0


def test_the_baseline_names_exactly_the_kinds(tmp_path: Path) -> None:
    root = _repo(tmp_path, {"svc/a.py": "x = 1\n"}, _EMPTY)
    _ = (root / _lint.RATCHET.baseline).write_text(
        json.dumps({"base-config-import": {}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="exactly the kinds"):
        _ = _lint.main([], repo_root=root, base_ref="HEAD")


def test_the_repository_baseline_matches_the_tree() -> None:
    measured = _ratchet.measure(_lint.RATCHET, _lint.REPO_ROOT)
    baseline = _ratchet.parse_baseline(
        _lint.RATCHET,
        (_lint.REPO_ROOT / _lint.RATCHET.baseline).read_text(encoding="utf-8"),
        _lint.RATCHET.baseline,
    )
    assert _ratchet.tree_problems(_lint.RATCHET, measured, baseline) == []
