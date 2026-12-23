# meiva:note
# The startup check of the dedicated Chrome profile (`profile.validate_local_state`).

from pathlib import Path

import meiva_meta_harness.desktop.browser.profile as bp


def test_validate_local_state_warns_without_mutating_profile(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    profile.mkdir()
    before = sorted(profile.iterdir())
    warning = bp.validate_local_state(profile, now=1_000.0)
    assert warning is not None
    assert "missing" in warning
    assert sorted(profile.iterdir()) == before
