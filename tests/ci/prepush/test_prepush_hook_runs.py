# meiva:note
# What the hook wrappers run when a commit or a push happens.
# The nested branch-diff run that takes no load threshold, the commit-stage ESLint run over
# changed files, and the artifact hooks whose inputs a branch only deleted. Each is exercised as a
# process against a throwaway repository; `test_prepush_selection.py` holds the CI-base selection
# those wrappers hand to `scripts/provision/prepush_frontend.py`, and `test_prepush_hooks.py` holds
# the guard, install and stage contracts.

# meiva:note
# Every subprocess call in this module runs git, bash or this interpreter against a throwaway
# repository built from fixture literals, so S603 has no untrusted command to flag.
# ruff: noqa: S603

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.ci.prepush.prepush_probe import hook_table, init_probe_repo, init_repo_with_origin_main

ROOT = Path(__file__).resolve().parents[3]
BRANCH_LINT = ROOT / "scripts/hooks/prepush-branch-lint.sh"
PRECOMMIT_ESLINT = ROOT / "scripts/hooks/precommit-eslint.sh"
MODULE = ROOT / "scripts/provision/prepush_branch_diff.py"


def _commit_all(repo: Path, message: str) -> None:
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", message], check=True)


# meiva:note
# The nested branch-diff run.


# meiva:note
# A checkout whose pre-push dispatcher runs every branch check as a probe that records the hook
# id, the base it resolved and the pushed head; `main` is already on its bare origin. Returns the
# checkout, the probed hooks, the record file and that base commit.
def _branch_check_probe(tmp_path: Path) -> tuple[Path, list[dict[str, Any]], Path, str]:
    repo = tmp_path / "checkout"
    init_probe_repo(repo)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    dispatcher = hook_table()["prepush-branch-checks"]
    assert dispatcher["stages"] == ["manual"]
    branch_check_ids = {
        "pyright",
        "meizel-check-full",
        "frontend-tsc",
        "frontend-eslint-full",
        "frontend-vitest",
        "lint-prepush-branch-diff",
    }
    checks = [hook for hook in hook_table().values() if hook["id"] in branch_check_ids]
    assert len(checks) == 6
    assert all("manual" in hook.get("stages", []) for hook in checks)
    assert all(hook.get("always_run") is True for hook in checks)
    base_script = "scripts/hooks/prepush-base.sh"
    (repo / base_script).parent.mkdir(parents=True)
    shutil.copy(ROOT / base_script, repo / base_script)
    seen = tmp_path / "seen"
    (repo / "probe.sh").write_text(
        f'base=$(bash {base_script}) || exit\nprintf "%s %s %s\\n" "$1" "$base" "$PRE_COMMIT_TO_REF" >> "{seen}"\n'
    )
    (repo / ".gitignore").write_text(".venv/\n")
    (repo / ".pre-commit-config.yaml").write_text(
        yaml.safe_dump(
            {
                "repos": [
                    {
                        "repo": "local",
                        "hooks": [
                            {**dispatcher, "stages": ["pre-push"]},
                            *(
                                {
                                    **hook,
                                    "entry": f"bash probe.sh {hook['id']}",
                                    "stages": ["manual"],
                                }
                                for hook in checks
                            ),
                        ],
                    }
                ]
            }
        )
    )
    _commit_all(repo, "base")
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=repo, check=True)
    subprocess.run(["git", "push", "-q", "origin", "HEAD:refs/heads/main"], cwd=repo, check=True)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    runner = repo / ".venv/bin/pre-commit"
    runner.parent.mkdir(parents=True)
    runner.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m pre_commit "$@"\n')
    runner.chmod(0o755)
    subprocess.run([str(runner), "install", "--hook-type", "pre-push"], cwd=repo, check=True)
    return repo, checks, seen, base


def test_git_push_refreshes_origin_once_for_all_branch_checks(tmp_path: Path) -> None:
    repo, checks, seen, base = _branch_check_probe(tmp_path)
    trace = tmp_path / "git-trace.jsonl"

    for branch in ("first", "second"):
        (repo / "branch.txt").write_text(branch)
        _commit_all(repo, branch)
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        result = subprocess.run(
            ["git", "push", "origin", f"HEAD:refs/heads/{branch}"],
            cwd=repo,
            env={**os.environ, "GIT_TRACE2_EVENT": str(trace)},
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert seen.read_text().splitlines() == [f"{hook['id']} {base} {head}" for hook in checks]
        seen.unlink()

    events = map(json.loads, trace.read_text().splitlines())
    fetches = [
        event["argv"]
        for event in events
        if event.get("event") == "start" and event["argv"][1:2] == ["fetch"]
    ]
    assert len(fetches) == 2


def test_branch_lint_skips_without_precommit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    init_repo_with_origin_main(repo)
    result = subprocess.run(
        ["bash", str(BRANCH_LINT)],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0
    assert "PRE-PUSH SKIPPED [branch-lint]: missing .venv/bin/pre-commit" in result.stderr


def test_branch_lint_runs_whatever_the_load_and_without_a_lock(tmp_path: Path) -> None:
    # meiva:note
    # The nested run costs about one commit over the same files, so a load threshold would only
    # make rebased commits go unchecked at random: with the threshold at zero and no lock
    # directory, it still runs the commit stage over merge-base..HEAD.
    repo = tmp_path / "repo"
    repo.mkdir()
    base_sha = init_repo_with_origin_main(repo)
    (repo / "change.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "change"], check=True)
    argv_log = tmp_path / "pre-commit-argv.json"
    fake = repo / ".venv/bin/pre-commit"
    fake.parent.mkdir(parents=True)
    fake.write_text(
        f"#!{sys.executable}\nimport json, sys\njson.dump(sys.argv[1:], open({str(argv_log)!r}, 'w'))\n"
    )
    fake.chmod(0o755)
    (repo / ".venv/bin/python").symlink_to(sys.executable)
    (repo / "scripts/provision").mkdir(parents=True)
    shutil.copy(MODULE, repo / "scripts/provision/prepush_branch_diff.py")
    result = subprocess.run(
        ["bash", str(BRANCH_LINT)],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
        env=dict(os.environ),
    )
    assert result.returncode == 0, result.stderr
    assert "SKIPPED" not in result.stderr
    # meiva:note
    # The recorded argv is compared whole, one flag per line, so the formatter leaves it alone
    # rather than re-wrapping the literal this test reads back.
    assert json.loads(argv_log.read_text()) == [
        "run",
        "--color",
        "never",
        "--hook-stage",
        "pre-commit",
        "--from-ref",
        base_sha,
        "--to-ref",
        "HEAD",
    ]


# meiva:note
# prepush-meizel.sh runs meizel once at the pre-push stage, so prepush-branch-lint.sh appends
# meizel-check-changed to SKIP without dropping any hooks the caller already asked pre-commit to skip.
@pytest.mark.parametrize(
    ("caller_skip", "expected_skip"),
    [
        (None, "meizel-check-changed"),
        ("ruff,trailing-whitespace", "ruff,trailing-whitespace,meizel-check-changed"),
    ],
)
def test_branch_lint_skips_commit_meizel_and_preserves_caller_skip(
    tmp_path: Path, caller_skip: str | None, expected_skip: str
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    init_repo_with_origin_main(repo)
    (repo / "change.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "change"], check=True)
    skip_log = tmp_path / "pre-commit-skip.json"
    fake = repo / ".venv/bin/pre-commit"
    fake.parent.mkdir(parents=True)
    fake.write_text(
        f"#!{sys.executable}\nimport json, os\njson.dump(os.environ.get('SKIP'), open({str(skip_log)!r}, 'w'))\n"
    )
    fake.chmod(0o755)
    (repo / ".venv/bin/python").symlink_to(sys.executable)
    (repo / "scripts/provision").mkdir(parents=True)
    shutil.copy(MODULE, repo / "scripts/provision/prepush_branch_diff.py")
    env = {name: value for name, value in os.environ.items() if name != "SKIP"}
    if caller_skip is not None:
        env["SKIP"] = caller_skip
    result = subprocess.run(
        ["bash", str(BRANCH_LINT)],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(skip_log.read_text()) == expected_skip


def test_eslint_keeps_commit_hook_and_scopes_push_contribution() -> None:
    # meiva:note
    # The changed-files hook runs at push; the whole-project one stays CI-only (manual stage).
    hooks = hook_table()
    changed, whole = hooks["frontend-eslint"], hooks["frontend-eslint-full"]
    assert changed["stages"] == ["pre-push", "manual"]
    assert changed["entry"] == "bash scripts/hooks/precommit-eslint.sh"
    assert "pass_filenames" not in changed, "it must be handed the changed files"
    assert whole["stages"] == ["manual"]
    assert whole["pass_filenames"] is False
    assert whole["entry"] == ".venv/bin/python scripts/provision/prepush_frontend.py eslint"


# meiva:note
# The commit-stage ESLint run over changed files.


@pytest.fixture
def eslint_repo(tmp_path: Path) -> tuple[Path, Path]:
    # meiva:note
    # A repo with fake `pnpm` / `node` that log how they were called, so the script's own
    # decisions (which files, whole project or not) can be read back. Returns (repo, call log dir).
    repo = tmp_path / "repo"
    (repo / "ui/web/node_modules/.bin").mkdir(parents=True)
    (repo / "ui/web/node_modules/.bin/eslint").write_text("")
    (repo / "ui/web/node_modules/.bin/eslint").chmod(0o755)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    calls = tmp_path / "calls"
    calls.mkdir()
    shims = tmp_path / "shims"
    shims.mkdir()
    for tool in ("pnpm", "node"):
        shim = shims / tool
        shim.write_text(f'#!/bin/sh\necho "{tool} $*" >> {calls / tool}\ncat > /dev/null\n')
        shim.chmod(0o755)
    return repo, calls


def _tool_calls(calls: Path, tool: str) -> list[str]:
    log = calls / tool
    return log.read_text().splitlines() if log.exists() else []


def _run_eslint_script(repo: Path, calls: Path, *paths: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PATH": f"{calls.parent / 'shims'}:{os.environ['PATH']}"}
    return subprocess.run(
        ["bash", str(PRECOMMIT_ESLINT), *paths],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
        env=env,
    )


def test_eslint_lints_just_the_changed_files(eslint_repo: tuple[Path, Path]) -> None:
    repo, calls = eslint_repo
    result = _run_eslint_script(repo, calls, "ui/web/src/a.tsx", "ui/web/src/lib/b.ts")
    assert result.returncode == 0, result.stderr
    assert _tool_calls(calls, "pnpm") == [
        "pnpm exec eslint --no-warn-ignored --max-warnings 0 src/a.tsx src/lib/b.ts"
    ]
    assert _tool_calls(calls, "node") == []


@pytest.mark.parametrize(
    "setup_path",
    [
        "ui/web/eslint.config.mjs",
        "ui/web/eslint-rules/sentence-case.mjs",
        "ui/web/package.json",
        "ui/web/pnpm-lock.yaml",
        "ui/web/pnpm-workspace.yaml",
        "ui/web/tsconfig.json",
    ],
)
def test_eslint_setup_change_lints_the_whole_project(
    eslint_repo: tuple[Path, Path], setup_path: str
) -> None:
    # meiva:note
    # The config, local rules and dependencies decide the verdict of files
    # that did not change, so editing one of them (even next to a source file) is a full run.
    repo, calls = eslint_repo
    result = _run_eslint_script(repo, calls, "ui/web/src/a.tsx", setup_path)
    assert result.returncode == 0, result.stderr
    assert _tool_calls(calls, "pnpm") == ["pnpm run lint"]
    assert _tool_calls(calls, "node") == []


def test_eslint_hook_triggers_on_every_setup_file() -> None:
    # meiva:note
    # Every path the script widens on must reach it: the hook's `files:` selects them.
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())
    hook = {h["id"]: h for r in config["repos"] for h in r["hooks"]}["frontend-eslint"]
    selected = re.compile(hook["files"])
    for path in re.findall(r"ui/web/[\w./*-]+", PRECOMMIT_ESLINT.read_text().split("case", 1)[1]):
        assert selected.search(path.replace("*", "x.mjs")), path


def test_eslint_skips_loudly_without_node_modules(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    result = subprocess.run(
        ["bash", str(PRECOMMIT_ESLINT), "ui/web/src/a.tsx"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 0
    assert "ESLINT SKIPPED: missing ui/web/node_modules" in result.stderr


# meiva:note
# The dispatcher is a manual-stage hook whose entry runs the manual stage, so that stage selects it
# again. The stand-in `pre-commit` below re-enters the dispatcher the way the real nested run does;
# a dispatcher that cannot refuse to re-enter would start it forever, so the stand-in stops after a
# few levels and the count shows whether the first nested call was already refused.
def test_dispatcher_never_reenters_its_own_stage(tmp_path: Path) -> None:
    repo = tmp_path / "checkout"
    init_repo_with_origin_main(repo)
    script = repo / "scripts/hooks/prepush-base.sh"
    script.parent.mkdir(parents=True)
    shutil.copy(ROOT / "scripts/hooks/prepush-base.sh", script)
    calls = tmp_path / "calls"
    stand_in = repo / ".venv/bin/pre-commit"
    stand_in.parent.mkdir(parents=True)
    stand_in.write_text(
        f'#!/bin/bash\necho x >> "{calls}"\n'
        f'[ "$(wc -l < "{calls}")" -lt 5 ] && bash scripts/hooks/prepush-base.sh --run-push-checks\n'
        "exit 0\n"
    )
    stand_in.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("_MEIVA_PREPUSH")}

    result = subprocess.run(
        ["bash", str(script), "--run-push-checks"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert len(calls.read_text().splitlines()) == 1
