# meiva:note
# Provisioning's real repository effects and per-invocation target capture.
# meiva:link meiva_builtins/features/memory/docs/memory-pool-scaffold.md

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from base.cluster.machine import MachineFacts
from base.paths import meiva_home, vault_dir
from base.paths.tests.homes import unit_home as unit_home
from base.toolchain.git.memory_repo import (
    MemoryBranchMismatch,
    MemoryRemoteMissing,
    init_local_repo,
    run_git,
)
from meiva_builtins.features.memory.setup import MemoryInitFacts, scaffold

_RUNNER = MachineFacts.of(name="runner", role="agent-runner")


@pytest.fixture(autouse=True)
def _home(unit_home: Path) -> None:
    del unit_home


# meiva:note
# The facts `meiva memory init` reads once from the command's environment, spelled out by the test
# (and the home this test points at, unless the test names one).
def _facts(
    *, keep_local: bool = False, remote: str = "", home: Path | None = None
) -> MemoryInitFacts:
    return MemoryInitFacts(
        home=meiva_home() if home is None else home,
        memory_keep_local=keep_local,
        memory_remote=remote,
    )


def test_existing_runner_mismatch_preserves_authored_work() -> None:
    target = vault_dir(home=meiva_home())
    init_local_repo("main", target)
    (target / "draft.md").write_text("unpublished")
    with pytest.raises(MemoryBranchMismatch, match="expected 'machine-runner'"):
        scaffold(machine=_RUNNER, facts=_facts())
    assert run_git("branch", "--show-current", cwd=target) == "main"
    assert (target / "draft.md").read_text() == "unpublished"
    assert not (target / "memory" / "MEMORY.md").exists()


def test_existing_authoring_checkout_does_not_need_a_remote() -> None:
    target = vault_dir(home=meiva_home())
    init_local_repo("machine-runner", target)
    curated = target / "memory" / "MEMORY.md"
    curated.parent.mkdir(exist_ok=True)
    curated.write_text("curated")
    before = run_git("rev-parse", "HEAD", cwd=target)
    scaffold(machine=_RUNNER, facts=_facts())
    assert run_git("rev-parse", "HEAD", cwd=target) == before
    assert curated.read_text() == "curated"
    assert run_git("config", "--get", "core.hooksPath", cwd=target) == ".githooks"
    scaffold(machine=_RUNNER, facts=_facts())
    assert curated.read_text() == "curated"


def test_keep_local_runner_creates_a_local_checkout() -> None:
    scaffold(machine=_RUNNER, facts=_facts(keep_local=True))
    root = vault_dir(home=meiva_home())
    assert run_git("branch", "--show-current", cwd=root) == "machine-runner"
    assert run_git("remote", cwd=root) == ""
    assert run_git("log", "-1", "--format=%s", cwd=root) == "init: local memory on machine-runner"
    assert (root / "memory" / "MEMORY.md").is_file()


def test_keep_local_strips_all_remotes_of_an_existing_checkout() -> None:
    target = vault_dir(home=meiva_home())
    init_local_repo("machine-runner", target)
    run_git("remote", "add", "origin", "/unused-origin", cwd=target)
    run_git("remote", "add", "backup", "/unused-backup", cwd=target)
    scaffold(machine=_RUNNER, facts=_facts(keep_local=True))
    assert run_git("remote", cwd=target) == ""


def test_a_fresh_checkout_clones_the_remote_the_facts_name(tmp_path: Path) -> None:
    source = tmp_path / "source"
    init_local_repo("main", source)
    (source / "note.md").write_text("note")
    run_git("add", "note.md", cwd=source)
    run_git("-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-qm", "n", cwd=source)
    head = run_git("rev-parse", "HEAD", cwd=source)
    run_git("branch", "machine-runner", cwd=source)
    remote = tmp_path / "remote.git"
    run_git("clone", "--bare", str(source), str(remote), cwd=tmp_path)

    scaffold(machine=_RUNNER, facts=_facts(remote=str(remote)))

    root = vault_dir(home=meiva_home())
    assert run_git("rev-parse", "HEAD", cwd=root) == head
    assert run_git("branch", "--show-current", cwd=root) == "machine-runner"
    assert run_git("remote", "get-url", "origin", cwd=root) == str(remote)


def test_a_fresh_checkout_without_a_remote_or_keep_local_fails_instead_of_starting_empty() -> None:
    with pytest.raises(MemoryRemoteMissing, match="MEIVA_MEMORY_REMOTE"):
        scaffold(machine=_RUNNER, facts=_facts())
    assert not (vault_dir(home=meiva_home()) / ".git").exists()


# meiva:note
# The checkout sits under the home the facts name, not under the home the process environment
# names: the two differ here, so a scaffold that resolved the home itself would create the pool in
# the environment's.
def test_the_checkout_sits_under_the_home_the_facts_name(tmp_path: Path) -> None:
    explicit = tmp_path / "explicit-home"
    explicit.mkdir()
    assert explicit != meiva_home()

    scaffold(machine=_RUNNER, facts=_facts(keep_local=True, home=explicit))

    assert (vault_dir(home=explicit) / ".githooks" / "pre-commit").is_file()
    assert not vault_dir(home=meiva_home()).exists()


def test_existing_broken_checkout_preserves_the_git_exception() -> None:
    (vault_dir(home=meiva_home()) / ".git").mkdir(parents=True)
    with pytest.raises(subprocess.CalledProcessError):
        scaffold(machine=_RUNNER, facts=_facts())


def test_fresh_clone_git_failure_is_classified(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="unrecognized failure shape") as failure:
        scaffold(machine=_RUNNER, facts=_facts(remote=str(tmp_path / "not-a-repository")))
    assert isinstance(failure.value.__cause__, subprocess.CalledProcessError)


def test_legacy_checkout_requires_explicit_migration() -> None:
    legacy = meiva_home() / "memory"
    init_local_repo("main", legacy)
    (legacy / "unpublished.md").write_text("keep this draft")
    before = run_git("rev-parse", "HEAD", cwd=legacy)
    with pytest.raises(RuntimeError, match="Legacy memory checkout found"):
        scaffold(machine=_RUNNER, facts=_facts())
    assert (legacy / "unpublished.md").read_text() == "keep this draft"
    assert run_git("rev-parse", "HEAD", cwd=legacy) == before
    assert not vault_dir(home=meiva_home()).exists()


def test_existing_vault_with_old_root_notes_requires_migration() -> None:
    root = vault_dir(home=meiva_home())
    init_local_repo("machine-runner", root)
    (root / "MEMORY.md").write_text("curated old layout")
    with pytest.raises(RuntimeError, match="legacy root-level notes"):
        scaffold(machine=_RUNNER, facts=_facts())
    assert not (root / "memory").exists()
    assert (root / "MEMORY.md").read_text() == "curated old layout"


@pytest.mark.parametrize(("enabled", "url"), [(False, "https://lfs.invalid"), (True, " ")])
def test_disabled_or_unconfigured_lfs_creates_no_files(
    tmp_path: Path, enabled: bool, url: str
) -> None:
    from base.packages.memory_config import MemoryConfig
    from meiva_builtins.features.memory.setup import configure_lfs

    configure_lfs(tmp_path, config=MemoryConfig(lfs_enabled=enabled, lfs_url=url))
    assert not (tmp_path / ".lfsconfig").exists()
    assert not (tmp_path / ".gitattributes").exists()


def test_lfs_convergence_preserves_custom_rules_and_updates_endpoint(tmp_path: Path) -> None:
    from base.packages.memory_config import MemoryConfig
    from meiva_builtins.features.memory.setup import configure_lfs

    (tmp_path / ".gitattributes").write_text("*.txt text\n")
    config = MemoryConfig(lfs_enabled=True, lfs_url=" https://lfs.invalid/path ")
    configure_lfs(tmp_path, config=config)
    configure_lfs(tmp_path, config=config)
    assert (
        run_git("config", "--file", str(tmp_path / ".lfsconfig"), "--get", "lfs.url", cwd=tmp_path)
        == "https://lfs.invalid/path"
    )
    rules = (tmp_path / ".gitattributes").read_text().splitlines()
    assert rules[0] == "*.txt text"
    assert len(rules) == 7
    assert "*.parquet filter=lfs diff=lfs merge=lfs -text" in rules
