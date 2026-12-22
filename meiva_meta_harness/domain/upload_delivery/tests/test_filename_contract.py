# meiva:note
# An attached file name is echoed into the note the agent reads, one line per file, so a control
# character in it could forge a line a reader takes for the framework's own. `clean_filename`
# replaces control characters at staging time.
# meiva:link meiva_meta_harness/domain/upload_delivery/docs/storage.md
from __future__ import annotations

import pytest

from meiva_meta_harness.domain.upload_delivery.naming import MAX_NAME_BYTES, clean_filename


@pytest.mark.parametrize(
    "name",
    ["report.txt", "quarterly report (final).pdf", "\u622a\u56fe.png", "ünïcode.txt"],
)
def test_ordinary_names_are_kept(name: str) -> None:
    assert clean_filename(name) == name


def test_clean_filename_strips_paths_replaces_controls_and_bounds_utf8_bytes() -> None:
    assert clean_filename("etc/passwd.txt") == "passwd.txt"
    assert clean_filename(r"C:\fakepath\photo.png") == "photo.png"
    assert clean_filename("evil\x1b[31m.txt") == "evil_[31m.txt"
    assert clean_filename("...") == "untitled"
    assert clean_filename("   ") == "untitled"
    long_cjk = "\u56fe" * 100 + ".png"
    cleaned = clean_filename(long_cjk)
    assert cleaned.endswith(".png")
    assert len(cleaned.encode()) <= MAX_NAME_BYTES
