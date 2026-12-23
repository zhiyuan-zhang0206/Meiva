# meiva:note
# The startup check of the dedicated Chrome profile (`profile.validate_local_state`).

import os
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


def test_validate_local_state_accepts_readable_regular_file(tmp_path: Path) -> None:
    profile = tmp_path / "profile"
    profile.mkdir()
    state = profile / "Local State"
    state.write_text("{}")
    assert bp.validate_local_state(profile, now=state.stat().st_mtime) is None


def test_validate_local_state_warns_when_mtime_is_unexpectedly_future_dated(
    tmp_path: Path,
) -> None:
    profile = tmp_path / "profile"
    profile.mkdir()
    state = profile / "Local State"
    state.write_text("{}")
    now = state.stat().st_mtime
    future = now + 600.0
    os.utime(state, (future, future))
    warning = bp.validate_local_state(profile, now=now)
    assert warning is not None
    assert "mtime" in warning
