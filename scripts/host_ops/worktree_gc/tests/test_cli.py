# meiva:note
# The round end to end, against a throwaway repository: the gate-closed night, a never-list
# entry, and a tree whose HEAD is detached. None of these reaches `gh`, so the suite answers
# fast and offline — which is the point of the paths being values.
# meiva:link scripts/host_ops/docs/worktree-gc.md

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from base.host.boundary.untyped import object_of
from scripts.host_ops.worktree_gc.cli import main
from scripts.host_ops.worktree_gc.values import object_dict


def git(cwd: Path, *args: str) -> str:
    # meiva:note
    # The suite's only doorway to git: a fixed argv against the throwaway repository it just made.
    return subprocess.run(  # noqa: S603
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "test")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "first")
    return repo


def base_args(tmp_path: Path, repo: Path, *extra: str) -> list[str]:
    # meiva:note
    # A run needs both off-limits files to exist; a test that is about one writes it first.
    for name, empty in (("hold.json", "{}"), ("never.txt", "")):
        if not (tmp_path / name).exists():
            (tmp_path / name).write_text(empty, encoding="utf-8")
    return [
        "--repo",
        str(repo),
        "--probe",
        "",
        "--probe-ledger",
        str(tmp_path / "probe-ledger.jsonl"),
        "--ws",
        str(tmp_path / "ws"),
        "--ledger",
        str(tmp_path / "ledger.jsonl"),
        "--never",
        str(tmp_path / "never.txt"),
        "--hold",
        str(tmp_path / "hold.json"),
        "--max",
        "1",
        *extra,
    ]


def ledger_rows(tmp_path: Path) -> list[dict[str, object]]:
    text = (tmp_path / "ledger.jsonl").read_text(encoding="utf-8")
    return [object_dict(object_of(json.loads, line)) for line in text.splitlines() if line.strip()]


def outcomes(tmp_path: Path) -> list[object]:
    return [row.get("result") for row in ledger_rows(tmp_path)]


def test_gate_closed_round_records_a_comfortable_volume(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    # Neither trigger can fire, however full the disk of the machine that runs this test is.
    never = ("--trigger-avail-gib", "0", "--trigger-used-pct", "101")
    assert main(base_args(tmp_path, repo, *never)) == 0
    out = capsys.readouterr().out
    assert "gate(avail<0G" in out and "-> closed" in out
    assert "judge: {" in out
    assert outcomes(tmp_path) == ["skip-disk-comfortable"]


PATH_VARIABLES = {
    "--probe": "WORKTREE_GC_PROBE",
    "--probe-ledger": "WORKTREE_GC_PROBE_LEDGER",
    "--ws": "WORKTREE_GC_WS",
    "--hold": "WORKTREE_GC_HOLD",
}


@pytest.mark.parametrize("flag", list(PATH_VARIABLES))
def test_a_path_nobody_named_stops_the_round(
    flag: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # meiva:note
    # Without the hold file the round would read "nothing is held" and delete a held tree, so a
    # missing path is an error before any tree is looked at.
    repo = make_repo(tmp_path)
    args = base_args(tmp_path, repo, "--trigger-avail-gib", "99999")
    at = args.index(flag)
    with pytest.raises(SystemExit) as stopped:
        _ = main(args[:at] + args[at + 2 :], environ={})
    assert stopped.value.code == 2
    assert f"the following arguments are required: {flag}\n" in capsys.readouterr().err
    assert not (tmp_path / "ledger.jsonl").exists()


@pytest.mark.parametrize("flag", ["--probe-ledger", "--ws", "--hold"])
def test_an_empty_path_variable_stops_the_round(
    flag: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    args = base_args(tmp_path, repo, "--trigger-avail-gib", "99999")
    at = args.index(flag)
    with pytest.raises(SystemExit) as stopped:
        _ = main(args[:at] + args[at + 2 :], environ={PATH_VARIABLES[flag]: ""})
    assert stopped.value.code == 2
    assert f"argument {flag}: must name a path" in capsys.readouterr().err


def test_the_variables_stand_in_for_the_flags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    git(repo, "worktree", "add", "-b", "feature", str(tmp_path / "one"))
    (tmp_path / "hold.json").write_text(json.dumps({"one": {"by": "someone"}}), encoding="utf-8")
    args = base_args(tmp_path, repo, "--trigger-avail-gib", "99999")
    environ: dict[str, str] = {}
    for flag, name in PATH_VARIABLES.items():
        at = args.index(flag)
        environ[name] = args[at + 1]
        del args[at : at + 2]
    assert main(args, environ=environ) == 0
    assert "held by someone" in capsys.readouterr().out
    assert (tmp_path / "one").is_dir()


@pytest.mark.parametrize("gate", ["0", "99999"])
@pytest.mark.parametrize(
    ("name", "content"),
    [("hold.json", None), ("hold.json", "not json"), ("hold.json", "[]"), ("never.txt", None)],
)
def test_an_unreadable_off_limits_file_stops_the_run(
    name: str,
    content: str | None,
    gate: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = make_repo(tmp_path)
    args = base_args(tmp_path, repo, "--trigger-avail-gib", gate)
    if content is None:
        (tmp_path / name).unlink()
    else:
        (tmp_path / name).write_text(content, encoding="utf-8")
    assert main(args) == 2
    said = capsys.readouterr()
    assert "stopped: " in said.err and str(tmp_path / name) in said.err
    assert said.out == ""
    assert not (tmp_path / "ledger.jsonl").exists()


def test_a_malformed_hold_on_a_tree_stops_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    git(repo, "worktree", "add", "-b", "feature", str(tmp_path / "one"))
    (tmp_path / "hold.json").write_text(json.dumps({"one": "someone"}), encoding="utf-8")
    assert main(base_args(tmp_path, repo, "--trigger-avail-gib", "99999")) == 2
    assert "one is not a JSON object" in capsys.readouterr().err
    assert (tmp_path / "one").is_dir()


def test_never_list_entry_skips_the_tree_without_touching_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    worktree = tmp_path / "one"
    git(repo, "worktree", "add", "-b", "feature", str(worktree))
    (tmp_path / "never.txt").write_text("one\n", encoding="utf-8")
    assert main(base_args(tmp_path, repo, "--trigger-avail-gib", "99999")) == 0
    out = capsys.readouterr().out
    assert "skipped-never-list" in out
    assert worktree.is_dir()
    assert "skipped-never-list" in outcomes(tmp_path)


def test_detached_head_outside_main_is_not_a_candidate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # meiva:note
    # A detached HEAD carrying a commit that main does not have has no PR to prove it is merged,
    # so the gate refuses it before asking `gh` anything.
    repo = make_repo(tmp_path)
    worktree = tmp_path / "detached"
    git(repo, "worktree", "add", "--detach", str(worktree))
    assert main(base_args(tmp_path, repo, "--trigger-avail-gib", "99999")) == 0
    out = capsys.readouterr().out
    assert "no-branch" in out
    assert worktree.is_dir()


def test_detached_head_already_in_main_is_a_candidate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # meiva:note
    # The same shape as above, one fact different: the head is an ancestor of `origin/main`, so
    # the tree holds nothing main lacks and there is no merge left to prove. The round must reach
    # the cool-off gates instead of stopping at "no-branch" -- which is what the old rule did to
    # two real trees.
    repo = make_repo(tmp_path)
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", str(repo), str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "fetch", "origin")
    worktree = tmp_path / "detached-in-main"
    git(repo, "worktree", "add", "--detach", str(worktree))

    assert (
        main(
            base_args(
                tmp_path,
                repo,
                "--trigger-avail-gib",
                "99999",
                "--dry-run",
                "--commit-cooloff-min",
                "0",
            )
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "no-branch" not in out
    assert "would-reclaim" in out
    assert worktree.is_dir()
