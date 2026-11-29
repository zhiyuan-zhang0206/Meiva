from collections.abc import Callable

from ..plan.roster import RosterRow


def forward_issues(
    rows: tuple[RosterRow, ...],
    expected: set[str],
    *,
    compatible: Callable[[str], bool],
) -> list[str]:
    if not expected:
        return ["No registered machines to certify"]
    by_name = {row.name: row for row in rows}
    if len(by_name) != len(rows):
        return ["Duplicate machine names in the roster"]
    issues = [f"{name}: missing from the live roster" for name in sorted(expected - by_name.keys())]
    for name, row in sorted(by_name.items()):
        if not row.online:
            issues.append(f"{name}: offline")
        elif row.identity_mismatch:
            issues.append(f"{name}: machine identity mismatch")
        elif row.running_sha is None or not compatible(row.running_sha):
            issues.append(f"{name}: incompatible running release {row.running_sha}")
        elif row.head_sha is None or not compatible(row.head_sha):
            issues.append(f"{name}: incompatible checkout {row.head_sha}")
    return issues
