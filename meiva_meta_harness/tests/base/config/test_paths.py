"""base.paths — per-agent workspace layout."""

import os
from pathlib import Path

from base import paths
from base.daemon import health
from base.daemon.endpoints import ServiceEndpoints


def test_daemon_pidfile_uses_run_directory_only(tmp_path: Path) -> None:
    current = (
        ServiceEndpoints.from_fields(lambda _name: None, runtime=paths.run_dir(tmp_path))
        .of("agent_host")
        .pidfile
    )
    assert current == tmp_path / "run" / "agent_host.pid"
    (tmp_path / current.name).write_text(str(os.getpid()))

    assert health.recorded_pid(current) is None

    current.parent.mkdir(parents=True)
    current.write_text(str(os.getpid()))
    assert health.recorded_pid(current) == os.getpid()


# ── prod_service_checkout_error (01:13 worktree accident) ──


def _home_with_source(unit_home: Path) -> Path:
    (unit_home / "source").mkdir(parents=True)
    return unit_home


def test_prod_checkout_guard_allows_the_homes_own_source(unit_home: Path) -> None:
    """A home's own source checkout is the one allowed launch site."""
    home = _home_with_source(unit_home)
    assert paths.prod_service_checkout_error(home / "source", home=home) is None


def test_prod_checkout_guard_refuses_dev_worktree(tmp_path: Path, unit_home: Path) -> None:
    """A worktree (under the home or anywhere else) must never launch a home's
    services: deleting the worktree removes the floor under the running fleet."""
    home = _home_with_source(unit_home)
    for repo in (home / "worktrees" / "meiva-2750-dev-wt", home / "source-wt", tmp_path / "Meiva"):
        err = paths.prod_service_checkout_error(repo, home=home)
        assert err is not None, repo
        assert str(home / "source") in err


def test_prod_checkout_guard_allows_a_home_without_source_any_checkout(
    tmp_path: Path, unit_home: Path
) -> None:
    """A home with no `source` of its own (a test or scratch home) runs whichever
    checkout's code launches it — the guard is about homes that have an owner."""
    assert not (unit_home / "source").exists()
    assert (
        paths.prod_service_checkout_error(tmp_path / "worktrees" / "dev-wt", home=unit_home) is None
    )


def test_file_anchored_roots_resolve_to_the_checkout_root() -> None:
    """Modules that locate the checkout from their own `__file__` count their
    package depth: the paths door lands on this checkout."""
    checkout = Path(__file__).resolve().parents[4]
    assert (checkout / "base" / "__init__.py").is_file()
    assert paths.repo_root() == checkout
