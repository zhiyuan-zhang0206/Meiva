from __future__ import annotations

import json
import subprocess
from pathlib import Path

from scripts.host_ops.release.client_release_baseline import needs_packaging


def _git(repository: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 -- git on a repository this test creates
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(repository: Path, path: str, text: str) -> str:
    target = repository / path
    target.parent.mkdir(parents=True, exist_ok=True)
    _ = target.write_text(text)
    _ = _git(repository, "add", "-A")
    _ = _git(repository, "commit", "-qm", text)
    return _git(repository, "rev-parse", "HEAD")


def test_packaging_follows_the_app_sources_since_the_published_commit(tmp_path: Path) -> None:
    _ = _git(tmp_path, "init", "-q", "--initial-branch=main")
    published = _commit(tmp_path, "ui/app/a.rs", "one")
    elsewhere = _commit(tmp_path, "other.py", "two")
    changed = _commit(tmp_path, "ui/app/a.rs", "three")
    manifest = tmp_path / "latest.json"

    assert needs_packaging(tmp_path, manifest, elsewhere)
    _ = manifest.write_text(json.dumps({"commit": published}))
    assert not needs_packaging(tmp_path, manifest, elsewhere)
    assert needs_packaging(tmp_path, manifest, changed)
