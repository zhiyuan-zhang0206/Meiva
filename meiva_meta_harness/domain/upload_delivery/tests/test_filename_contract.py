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
    [
        "quarterly report (final).pdf",
        "ünïcode.txt",
        # What macOS calls a screenshot: a narrow no-break space stands before PM.
        "Screenshot 2026-12-28 at 3.05.12\u202fPM.png",
        "ideographic\u3000space.txt",
        "family \U0001f468\u200d\U0001f469\u200d\U0001f467.png",
    ],
)
def test_ordinary_names_are_kept(name: str) -> None:
    assert clean_filename(name) == name


def test_clean_filename_strips_paths_replaces_controls_and_bounds_utf8_bytes() -> None:
    assert clean_filename("etc/passwd.txt") == "passwd.txt"
    assert clean_filename(r"C:\fakepath\photo.png") == "photo.png"
    assert clean_filename("evil\x1b[31m.txt") == "evil_[31m.txt"
    # Each of these also ends a line, or reorders the text around it.
    assert clean_filename("a\x85b\u2028c\u2029d\u202ee.txt") == "a_b_c_d_e.txt"
    assert clean_filename("...") == "untitled"
    assert clean_filename("   ") == "untitled"
    long_cjk = "\u56fe" * 100 + ".png"
    cleaned = clean_filename(long_cjk)
    assert cleaned.endswith(".png")
    assert len(cleaned.encode()) <= MAX_NAME_BYTES
