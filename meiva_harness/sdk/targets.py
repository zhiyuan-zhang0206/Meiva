# meiva:note
# How a batch of independent targets fails, shared by `meiva.understand` and `meiva.web.fetch`.

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from loguru import logger

from meiva.sdk_surface.operations.batching.batch import run_batch

__all__ = ["TargetFailure", "run_targets"]


# meiva:note
# A target that got no answer while others of its batch did.
@dataclass(frozen=True)
class TargetFailure:
    reason: str


# meiva:note
# Answer every target, in input order. A target that fails leaves the others alone: its place holds
# a `TargetFailure`. When no target got an answer there is nothing to return, so the failure is
# raised: a single one as it is, several as one `error_type` that gives the reason of each.
def run_targets[T](
    targets: Sequence[T],
    answer: Callable[[T], str],
    max_concurrent: int | None,
    *,
    error_type: type[Exception],
) -> list[str | TargetFailure]:
    def outcome(target: T) -> str | Exception:
        try:
            return answer(target)
        except Exception as error:
            return error

    def reason(error: Exception) -> str:
        if isinstance(error, (error_type, OSError)):
            return str(error)
        # The words of an unknown error may quote the request, so the caller gets only its type.
        logger.opt(exception=error).error("a batch target failed with an unknown error")
        return f"the model operation failed ({type(error).__name__})"

    outcomes = asyncio.run(run_batch(list(targets), outcome, max_concurrent))
    errors = [each for each in outcomes if isinstance(each, Exception)]
    if errors and len(errors) == len(outcomes):
        if len(errors) == 1:
            raise errors[0]
        reasons = "; ".join(f"targets[{i}]: {reason(error)}" for i, error in enumerate(errors))
        raise error_type(f"every target failed: {reasons}") from errors[0]
    return [
        TargetFailure(reason(each)) if isinstance(each, Exception) else each for each in outcomes
    ]
