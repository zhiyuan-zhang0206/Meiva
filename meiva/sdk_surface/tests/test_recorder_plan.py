# meiva:note
# `meiva/sdk_surface/pure/plans/call_counting/recorder_plan.py` unit tests: what makes a callable a
# call-counting recorder (by identity, not by a copied attribute), what stripping the recorders
# leaves and what an uninstall puts back. Asserted by value; the installed recorders are covered by
# `meiva/tests/test_call_counting.py`.

from __future__ import annotations

import functools
from collections.abc import Callable

from meiva.sdk_surface.pure.plans.call_counting.recorder_plan import (
    RECORDER_MARK,
    is_recorder,
    restore_target,
)


def _base(value: int) -> int:
    return value


def _recorder_over(inner: Callable[..., int]) -> Callable[..., int]:
    @functools.wraps(inner)
    def recorder(*args: int) -> int:
        return inner(*args)

    setattr(recorder, RECORDER_MARK, recorder)
    return recorder


def _plugin_wrapper_over(inner: Callable[..., int]) -> Callable[..., int]:
    @functools.wraps(inner)
    def wrapper(*args: int) -> int:
        return inner(*args)

    return wrapper


def test_a_wrapper_that_copied_a_recorders_attributes_is_not_one() -> None:
    recorder = _recorder_over(_base)
    wrapper = _plugin_wrapper_over(recorder)
    assert getattr(wrapper, RECORDER_MARK) is recorder
    assert not is_recorder(wrapper)


def test_an_uninstall_restores_what_a_recorder_wraps_and_leaves_the_rest_alone() -> None:
    recorder = _recorder_over(_base)
    assert restore_target(recorder) is _base
    assert restore_target(_base) is None
    assert restore_target(None) is None
    assert restore_target(_plugin_wrapper_over(recorder)) is None
