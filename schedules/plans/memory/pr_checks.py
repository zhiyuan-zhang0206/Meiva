# meiva:note
# What the checks of a memory sync pull request say. `rollup` is `gh`'s `statusCheckRollup`:
# a check run carries `status`/`conclusion`, a commit status carries `state`. A pull request
# with no checks at all has nothing to wait for.
# meiva:link schedules/README.md

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

__all__ = ["CheckVerdict", "judge_checks"]

_PASSED = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_WAITING = frozenset({"", "PENDING", "EXPECTED"})


@dataclass(frozen=True, slots=True)
class CheckVerdict:
    failed: tuple[str, ...]
    pending: bool


def judge_checks(rollup: Sequence[Mapping[str, object]]) -> CheckVerdict:
    failed: list[str] = []
    pending = False
    for check in rollup:
        result = str(check.get("conclusion") or check.get("state") or "")
        if result in _WAITING:
            pending = True
        elif result not in _PASSED:
            failed.append(str(check.get("name") or check.get("context")))
    return CheckVerdict(tuple(failed), pending)
