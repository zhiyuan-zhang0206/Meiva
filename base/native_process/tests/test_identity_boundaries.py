from __future__ import annotations

import pytest

from base.native_process.ownership import process_birth_key


def test_positive_ticks_are_the_birth_identity() -> None:
    assert process_birth_key(41, 100.0, 123, platform="linux") == (41, "ticks", 123)


def test_non_linux_without_ticks_keeps_the_exact_timestamp() -> None:
    assert process_birth_key(41, 100.01, None, platform="darwin") == (41, "timestamp", 100.01)


def test_linux_without_ticks_never_uses_the_timestamp() -> None:
    with pytest.raises(RuntimeError, match="missing Linux start ticks for PID 41"):
        process_birth_key(41, 100.0, None, platform="linux")


@pytest.mark.parametrize("ticks", [0, True])
def test_invalid_ticks_never_form_a_birth_key(ticks: int) -> None:
    with pytest.raises(ValueError, match="native start ticks must be a positive integer"):
        process_birth_key(41, 100.0, ticks, platform="linux")
