from __future__ import annotations

import stat
from pathlib import Path

import pytest

from base.host import private_storage


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_private_opener_leaves_hard_link_untouched(tmp_path: Path) -> None:
    original = tmp_path / "original"
    _ = original.write_text("original content")
    original.chmod(0o644)
    link = tmp_path / "linked.jsonl"
    link.hardlink_to(original)

    with (
        pytest.raises(OSError, match="unshared file"),
        open(link, "w", opener=private_storage.open_private_file),
    ):
        pytest.fail("the private opener accepted a hard link")

    assert original.read_text() == "original content"
    assert _mode(original) == 0o644


def test_private_file_repairs_mode_drift(tmp_path: Path) -> None:
    target = tmp_path / "secret"
    target.write_bytes(b"secret")
    target.chmod(0o644)

    private_storage.ensure_private_file(target)

    assert target.read_bytes() == b"secret"
    assert _mode(target) == 0o600


def test_private_file_preserves_owner_execute_permission(tmp_path: Path) -> None:
    target = tmp_path / "hook"
    target.write_text("#!/bin/sh\nexit 0\n")
    target.chmod(0o744)

    private_storage.ensure_private_file(target)

    assert _mode(target) == 0o700


def test_private_write_replaces_existing_content_without_permissive_intermediate(
    tmp_path: Path,
) -> None:
    target = tmp_path / "secret"
    target.write_bytes(b"old")
    target.chmod(0o644)

    private_storage.write_private_bytes(target, b"new")

    assert target.read_bytes() == b"new"
    assert _mode(target) == 0o600
    assert list(tmp_path.glob(".*.tmp")) == []
