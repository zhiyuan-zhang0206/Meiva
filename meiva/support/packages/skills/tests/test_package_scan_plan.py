# meiva:note
# What the install-time package scan decides about a package as a whole, asserted as values: the
# order of its findings and which paths are package content. No file is read; `test_scan.py` scans
# real package trees.

from __future__ import annotations

import os
import stat

import pytest

from meiva.support.packages.skills.package_scan_plan import package_file_size


def _stat(mode: int, size: int = 7) -> os.stat_result:
    return os.stat_result((mode, 1, 1, 1, 0, 0, size, 0, 0, 0, 0.0, 0.0, 0.0, 0, 0, 0))


_REGULAR = _stat(stat.S_IFREG | 0o644, size=123)


@pytest.mark.parametrize(
    ("parts", "expected"),
    [
        ((".git", "config"), None),
        (("not.git", "x"), 123),
    ],
)
def test_vcs_and_build_directories_are_not_package_files(
    parts: tuple[str, ...], expected: int | None
) -> None:
    assert package_file_size(parts, _REGULAR) == expected
