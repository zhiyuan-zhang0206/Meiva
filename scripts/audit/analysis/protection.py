# meiva:note
# What the branch-protection audit promises: the GitHub branch-protection admission gate and
# active workflow checks. `branch_protection.py` runs read-only `gh` queries and prints; which
# status checks must be required, which workflow files must be active, and how a GitHub payload
# differs from that contract are decided here.
# meiva:link scripts/audit/docs/audit.md

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import TypeGuard

__all__ = [
    "app_provided_checks",
    "audit_target",
    "drift_report",
    "encode_branch",
    "expected_checks",
    "mapping",
]

# The CI aggregate requires each applicable lane to succeed on the PR head.
_ADMISSION_CHECKS = frozenset({"GitGuardian Security Checks", "PR CI result"})
# meiva:note
# Required checks whose verdict comes from a GitHub App rather than a job in `ci.yml`: the name never
# appears among that workflow's jobs, so a contract test that maps every required check to a job would
# call this one missing. Membership here is not a claim that the app is installed or has run — the audit
# reads the live setting, and a required check the app stops reporting blocks merges on its own.
_APP_PROVIDED_CHECKS = frozenset({"GitGuardian Security Checks"})

_GITHUB_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_REMOTE_REPO = re.compile(r"(?:github\.com[:/])([^/]+)/([^/]+?)(?:\.git)?$")
# meiva:note
# The workflows this audit requires to be active. `ci-rerun.yml` was dropped: it was
# disabled by hand after a commit had already
# removed its "run the full CI again after every merge" behaviour, and its payload prefilter leaves
# it almost nothing to do (the last five runs were all `skipped`). It reruns failed jobs on a pull
# request's first attempt; it produces no admission conclusion, so switching it off weakens no
# gate, while an audit that keeps reporting it would bury the next real drift.
# meiva:note
# Reconsider that removal if an automatic rerun of first-attempt flaky failures becomes a required
# capability again, or if a workflow in this tuple starts carrying a merge-blocking conclusion.
_REQUIRED_WORKFLOWS = (".github/workflows/ci.yml",)
_SAFE_URL_BYTES = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-~")


# meiva:note
# The repository to audit: the one the user names, or the one this checkout's origin remote
# names (github.com over https or ssh, with or without `.git`), which the caller reads. A name
# that is not `owner/repo`, an empty branch, or a remote that names no GitHub repository is an
# user error rather than a guess.
def audit_target(repo: str | None, branch: str, remote_url: str | None) -> str:
    if not branch:
        raise ValueError("--branch must not be empty")
    chosen = repo if repo is not None else _parse_remote(remote_url or "")
    if _GITHUB_REPO.fullmatch(chosen) is None:
        raise ValueError("--repo must have the form owner/repo")
    return chosen


def _parse_remote(url: str) -> str:
    match = _REMOTE_REPO.search(url.strip())
    if match is None:
        raise ValueError("origin is not a GitHub repository URL")
    return f"{match.group(1)}/{match.group(2)}"


def encode_branch(branch: str) -> str:
    # meiva:note
    # The branch name as a URL path segment: anything outside the safe set is percent-encoded.
    return "".join(
        chr(byte) if byte in _SAFE_URL_BYTES else f"%{byte:02X}" for byte in branch.encode("utf-8")
    )


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_str_dict(value: object) -> TypeGuard[dict[str, object]]:
    return _is_raw_dict(value) and all(isinstance(key, str) for key in value)


def _is_object_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _is_str_list(value: object) -> TypeGuard[list[str]]:
    return _is_object_list(value) and all(isinstance(item, str) for item in value)


def mapping(value: object, location: str) -> dict[str, object]:
    # meiva:note
    # A JSON object with string keys, or TypeError naming `location`.
    if not _is_raw_dict(value):
        raise TypeError(f"{location} must be a mapping")
    if not _is_str_dict(value):
        raise TypeError(f"{location} keys must be strings")
    return value


def _list(value: object, location: str) -> list[object]:
    if not _is_object_list(value):
        raise TypeError(f"{location} must be a list")
    return value


def app_provided_checks() -> frozenset[str]:
    return _APP_PROVIDED_CHECKS


def expected_checks() -> frozenset[str]:
    # meiva:note
    # Return the branch-protection admission gate.
    return _ADMISSION_CHECKS


def _string_set(value: object, location: str) -> frozenset[str]:
    items = _list(value, location)
    if not _is_str_list(items):
        raise TypeError(f"{location} entries must be strings")
    return frozenset(items)


# meiva:note
# The branch resource (`GET /repos/{repo}/branches/{branch}`) is what a token without administration
# access can read. It names the required checks and whom they bind: `everyone`, `non_admins`
# (administrators may merge past them) or `off`. It does not carry the "branch must be up to date"
# setting, so the audit does not check that one; turning it on only makes merging slower.
def _required_check_findings(
    branch_payload: Mapping[str, object], expected: frozenset[str]
) -> list[str]:
    protection = mapping(branch_payload["protection"], "protection")
    status_checks = mapping(protection["required_status_checks"], "required_status_checks")
    level = status_checks["enforcement_level"]
    if level == "off":
        return ["branch protection has no required_status_checks"]
    if level not in ("everyone", "non_admins"):
        raise ValueError(f"unknown required_status_checks.enforcement_level: {level!r}")

    findings: list[str] = []
    contexts = _string_set(status_checks["contexts"], "required_status_checks.contexts")
    missing = expected - contexts
    extra = contexts - expected
    if missing:
        findings.append("missing required status checks: " + ", ".join(sorted(missing)))
    if extra:
        findings.append("extra required status checks: " + ", ".join(sorted(extra)))
    if level != "everyone":
        findings.append("branch protection must enforce rules for administrators")
    return findings


def drift_report(
    branch_payload: Mapping[str, object],
    expected: frozenset[str],
    workflows_payload: Mapping[str, object],
) -> list[str]:
    # meiva:note
    # Return human-readable differences from the branch-protection contract.
    findings = _required_check_findings(branch_payload, expected)

    workflow_entries = _list(workflows_payload["workflows"], "workflows")
    live_workflows: dict[str, str] = {}
    for index, value in enumerate(workflow_entries):
        workflow = mapping(value, f"workflows[{index}]")
        path = workflow["path"]
        state = workflow["state"]
        if not isinstance(path, str) or not isinstance(state, str):
            raise TypeError(f"workflows[{index}].path and state must be strings")
        if path in live_workflows:
            raise ValueError(f"duplicate workflow path in GitHub response: {path}")
        live_workflows[path] = state

    for path in _REQUIRED_WORKFLOWS:
        name = Path(path).name
        if path not in live_workflows:
            findings.append(f"workflow {name} is missing on GitHub")
        elif live_workflows[path] != "active":
            findings.append(f"workflow {name} is not active (state={live_workflows[path]})")

    return findings
