# meiva:note
# `meiva/sdk_surface/operations/batching/batch_plan.py` unit tests: the `max_concurrent` contract every SDK
# batch API shares, asserted by value.

from __future__ import annotations

from collections.abc import Callable

import pytest

from meiva.sdk_surface.operations.batching.batch_plan import (
    validate_max_concurrent,
)

# meiva:note
# The cap check through a permissive view: the values below are the ones its annotation refuses, and
# the point of the tests is that the runtime check refuses them too.
_permissive: Callable[..., None] = validate_max_concurrent


# meiva:note
# The shared knob keeps the per-API messages: bad values fail fast with the fragments the
# entry-point tests assert ("at least 1" / "int or None").
def test_validate_max_concurrent_rejects_a_cap_below_one() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        validate_max_concurrent(0, example="x")


# meiva:note
# A bool is refused: it is an int subclass, but `True` as a concurrency cap is a bug. It reaches
# the check through `_permissive` because the annotation refuses it by construction.
def test_validate_max_concurrent_rejects_a_non_int_cap() -> None:
    with pytest.raises(TypeError, match="int or None"):
        _permissive(True, example="x")
