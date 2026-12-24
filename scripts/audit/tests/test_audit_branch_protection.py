from __future__ import annotations

import json
from typing import NoReturn

import pytest

from scripts.audit import branch_protection as audit
from scripts.audit.analysis import (
    drift_report,
)

_ADMISSION_CHECKS = frozenset({"GitGuardian Security Checks", "PR CI result"})
_EXPECTED_CHECKS = _ADMISSION_CHECKS


def _protection(
    contexts: list[str] | None = None,
    *,
    level: str = "everyone",
) -> dict[str, object]:
    return {
        "protected": level != "off",
        "protection": {
            "enabled": level != "off",
            "required_status_checks": {
                "contexts": list(_EXPECTED_CHECKS) if contexts is None else contexts,
                "enforcement_level": level,
            },
        },
    }


def _workflows(*, ci_state: str = "active", rerun_state: str = "active") -> dict[str, object]:
    return {
        "workflows": [
            {"path": ".github/workflows/ci.yml", "state": ci_state},
            {"path": ".github/workflows/ci-rerun.yml", "state": rerun_state},
        ]
    }


def _fake_gh(protection: dict[str, object], workflows: dict[str, object]):
    def fake(args: list[str]) -> str:
        endpoint = args[-1]
        if endpoint.endswith("/branches/main"):
            return json.dumps(protection)
        if endpoint.endswith("/actions/workflows"):
            return json.dumps(workflows)
        raise AssertionError(f"unexpected gh API endpoint: {endpoint}")

    return fake


def test_drift_report_accepts_the_exact_live_contract() -> None:
    assert drift_report(_protection(), _EXPECTED_CHECKS, _workflows()) == []


def test_drift_report_names_missing_contexts() -> None:
    contexts = sorted(_EXPECTED_CHECKS - {"PR CI result"})
    assert drift_report(_protection(contexts), _EXPECTED_CHECKS, _workflows()) == [
        "missing required status checks: PR CI result"
    ]


def test_drift_report_names_extra_contexts() -> None:
    contexts = [*_EXPECTED_CHECKS, "legacy"]
    assert drift_report(_protection(contexts), _EXPECTED_CHECKS, _workflows()) == [
        "extra required status checks: legacy"
    ]


def test_drift_report_requires_admin_enforcement() -> None:
    assert drift_report(_protection(level="non_admins"), _EXPECTED_CHECKS, _workflows()) == [
        "branch protection must enforce rules for administrators"
    ]


def test_drift_report_names_a_branch_without_required_checks() -> None:
    assert drift_report(_protection([], level="off"), _EXPECTED_CHECKS, _workflows()) == [
        "branch protection has no required_status_checks"
    ]


def test_an_unknown_enforcement_level_is_an_error_not_a_verdict(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _fake_gh(_protection(level="some_new_level"), _workflows())
    assert audit.main(["--repo", "owner/repo", "--json"], run_gh_fn=fake) == 2
    assert "some_new_level" in capsys.readouterr().out


def test_drift_report_detects_an_inactive_workflow() -> None:
    assert drift_report(
        _protection(), _EXPECTED_CHECKS, _workflows(ci_state="disabled_manually")
    ) == ["workflow ci.yml is not active (state=disabled_manually)"]


def test_cli_reports_drift_and_exits_one(capsys: pytest.CaptureFixture[str]) -> None:
    protection = _protection(sorted(_EXPECTED_CHECKS - {"PR CI result"}))

    assert (
        audit.main(
            ["--repo", "owner/repo", "--json"],
            run_gh_fn=_fake_gh(protection, _workflows()),
        )
        == 1
    )
    assert capsys.readouterr().out.rstrip().endswith("AUDIT_RESULT=drift")


def test_cli_reports_verification_errors_and_exits_two(
    capsys: pytest.CaptureFixture[str],
) -> None:

    def missing_gh(_args: list[str]) -> NoReturn:
        raise FileNotFoundError("gh")

    assert audit.main(["--repo", "owner/repo", "--json"], run_gh_fn=missing_gh) == 2
    assert capsys.readouterr().out.rstrip().endswith("AUDIT_RESULT=error")
