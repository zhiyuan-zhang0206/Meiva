from dataclasses import replace

import pytest

from cli.fleet_update.plan.roster import RosterRow
from cli.fleet_update.probes.forward_readiness import forward_issues

_GATEWAY = RosterRow("gateway", True, False, "compatible", "compatible", True)
_RUNNER = replace(_GATEWAY, name="runner", running_sha="later")


@pytest.mark.parametrize(
    ("rows", "issues"),
    [
        ((_GATEWAY, _RUNNER), []),
        (
            (_GATEWAY, replace(_RUNNER, running_sha="old")),
            ["runner: incompatible running release old"],
        ),
        ((_GATEWAY, replace(_RUNNER, head_sha="old")), ["runner: incompatible checkout old"]),
        ((_GATEWAY, replace(_RUNNER, online=False)), ["runner: offline"]),
        ((_GATEWAY,), ["runner: missing from the live roster"]),
        (
            (_GATEWAY, replace(_RUNNER, identity_mismatch=True)),
            ["runner: machine identity mismatch"],
        ),
    ],
)
def test_forward_readiness_requires_every_registered_machine(
    rows: tuple[RosterRow, ...], issues: list[str]
) -> None:
    assert (
        forward_issues(
            rows, {"gateway", "runner"}, compatible=lambda sha: sha in {"compatible", "later"}
        )
        == issues
    )
