from __future__ import annotations

import json
import os
import sys
import urllib.error
from pathlib import Path

import pytest

from base.host.proc import run_bounded
from meiva_meta_harness.host.net.tests.fake_url_opener import Answer, FakeUrlOpener
from meiva_meta_harness.host.system.tests.fake_commands import FakeCommands, Reply
from scripts.ci import dependency_audit as audit


@pytest.mark.parametrize("exit_code", [1])
def test_audit_accepts_complete_findings(tmp_path: Path, exit_code: int) -> None:
    commands = FakeCommands()
    commands.on(["pnpm", "audit"], Reply(returncode=exit_code, stdout='{"advisories": {}}'))
    assert audit.run_json(["pnpm", "audit"], tmp_path, run=commands) == {"advisories": {}}
    assert commands.calls[0].timeout == 600
    assert commands.calls[0].kwargs["cwd"] == tmp_path


@pytest.mark.parametrize(
    ("exit_code", "stdout"),
    [(1, '{"error": {"code": "ENOAUDIT"}}')],
)
def test_audit_rejects_registry_and_tool_errors(
    tmp_path: Path, exit_code: int, stdout: str
) -> None:
    commands = FakeCommands()
    commands.on(
        ["pnpm", "audit"],
        Reply(returncode=exit_code, stdout=stdout, stderr="private registry details"),
    )
    with pytest.raises(RuntimeError, match="pnpm reported an audit error") as error:
        audit.run_json(["pnpm", "audit"], tmp_path, run=commands)
    assert "private registry details" not in str(error.value)


def _osv(severity: str | None):
    def fetch(url: str):
        if url.endswith("PYSEC-1"):
            raise urllib.error.URLError("no record")
        return {"database_specific": {"severity": severity} if severity else {}}

    return fetch


def test_an_ungradable_advisory_is_unknown_not_dropped() -> None:
    assert audit.osv_severity(["GHSA-a"], _osv(None)) == "unknown"
    assert audit.osv_severity(["PYSEC-1"], _osv("HIGH")) == "unknown"


def test_python_findings_carry_osv_severity_and_fix_versions() -> None:
    uv_json = {
        "vulnerabilities": [
            {
                "dependency": {"name": "pyjwt", "version": "2.14.0"},
                "id": "PYSEC-1",
                "display_id": "PYSEC-1",
                "aliases": ["GHSA-a", "CVE-1"],
                "summary": "DoS",
                "fix_versions": ["2.15.0"],
            }
        ]
    }
    (found,) = audit.python_vulnerabilities(uv_json, _osv("CRITICAL"))
    assert (found.package, found.severity, found.fix) == ("pyjwt", "critical", "2.15.0")


def test_pnpm_findings_flatten_the_advisories_map() -> None:
    pnpm_json = {
        "advisories": {
            "1001": {
                "id": 1001,
                "module_name": "brace-expansion",
                "severity": "high",
                "github_advisory_id": "GHSA-brace",
                "title": "CPU denial of service",
                "vulnerable_versions": "<1.1.21",
                "patched_versions": ">=1.1.21",
                "findings": [
                    {"version": "1.1.11", "paths": [".>eslint>brace-expansion"], "dev": True}
                ],
            },
            "1002": {
                "id": 1002,
                "module_name": "next",
                "severity": "moderate",
                "github_advisory_id": "GHSA-next",
                "title": "Middleware bypass",
                "vulnerable_versions": "<16.4.1",
                "patched_versions": "<0.0.0",
                "findings": [{"version": "16.3.8", "paths": [".>next"], "dev": False}],
            },
        }
    }
    brace, nxt = audit.pnpm_vulnerabilities(pnpm_json)
    assert (brace.severity, brace.advisory, brace.fix) == ("high", "GHSA-brace", ">=1.1.21")
    assert (nxt.version, nxt.fix, nxt.summary) == ("16.3.8", "none", "Middleware bypass")


def _pnpm_findings(
    patched_versions: str,
    *,
    dev: bool = True,
    paths: list[str] | None = None,
) -> dict[str, object]:
    return {
        "advisories": {
            "2001": {
                "id": 2001,
                "module_name": "braces",
                "severity": "high",
                "github_advisory_id": "GHSA-braces",
                "title": "stack exhaustion",
                "vulnerable_versions": "<=3.0.3",
                "patched_versions": patched_versions,
                "findings": [
                    {
                        "version": "3.0.3",
                        "paths": paths if paths is not None else [".>shadcn>braces"],
                        "dev": dev,
                    }
                ],
            }
        }
    }


def _dev_roots() -> frozenset[str]:
    return audit.pnpm_dev_only_roots(
        "lockfileVersion: '9.0'\n\n"
        "importers:\n"
        "  .:\n"
        "    dependencies:\n"
        "      next:\n"
        "        specifier: 16.3.8\n"
        "        version: 16.3.8\n"
        "    devDependencies:\n"
        "      shadcn:\n"
        "        specifier: ^4.10.0\n"
        "        version: 4.21.1\n"
    )


@pytest.mark.parametrize("patched", ["<0.0.0"], ids=["no-fix"])
def test_a_dev_only_finding_without_a_forward_fix_is_listed_but_not_actionable(
    patched: str,
) -> None:
    (found,) = audit.pnpm_vulnerabilities(_pnpm_findings(patched), _dev_roots())
    assert found.dev_only_no_fix
    assert not audit.is_actionable([found], [])
    report = audit.render([found], [])
    assert "| high | braces |" in report
    assert "not actionable" in report


def test_a_dev_only_finding_with_an_upgrade_stays_actionable() -> None:
    (found,) = audit.pnpm_vulnerabilities(_pnpm_findings(">=3.0.4"), _dev_roots())
    assert not found.dev_only_no_fix
    assert audit.is_actionable([found], [])


def test_a_production_finding_without_a_forward_fix_stays_actionable() -> None:
    (found,) = audit.pnpm_vulnerabilities(
        _pnpm_findings("<0.0.0", dev=False, paths=[".>next>braces"]), _dev_roots()
    )
    assert not found.dev_only_no_fix
    assert audit.is_actionable([found], [])


def test_a_mixed_dev_and_production_finding_stays_actionable() -> None:
    paths = [".>shadcn>braces", ".>next>braces"]
    (found,) = audit.pnpm_vulnerabilities(
        _pnpm_findings("<0.0.0", dev=True, paths=paths), _dev_roots()
    )
    assert not found.dev_only_no_fix
    assert audit.is_actionable([found], [])


def test_pnpm_audit_rejects_missing_advisories_map() -> None:
    with pytest.raises(TypeError, match="missing advisories"):
        audit.pnpm_vulnerabilities({})


def test_report_runs_uv_and_pnpm_audits(tmp_path: Path) -> None:
    commands = FakeCommands()
    commands.on(
        "uv",
        Reply(
            stdout=json.dumps(
                {
                    "vulnerabilities": [
                        {
                            "dependency": {"name": "sample", "version": "1"},
                            "id": "GHSA-sample",
                            "display_id": "GHSA-sample",
                            "aliases": [],
                            "summary": "sample finding",
                            "fix_versions": ["2"],
                        }
                    ]
                }
            )
        ),
    )
    commands.on("pnpm", Reply(stdout='{"advisories": {}}'))
    opener = FakeUrlOpener()
    opener.on(
        "https://api.osv.dev/", Answer(json.dumps({"database_specific": {"severity": "HIGH"}}))
    )
    output = tmp_path / "report.md"
    assert audit.main(["--out", str(output)], run=commands, open_url=opener) == 0
    assert list(commands.argvs[0]) == [
        "uv",
        "audit",
        "--frozen",
        "--output-format",
        "json",
    ]
    report = output.read_text()
    assert report.startswith("Weekly dependency audit")
    assert "| high | sample |" in report
    assert all(call.timeout == 600 for call in commands.calls[:2])
    assert [call.timeout for call in opener.calls] == [30]


def _binary(pinned: str, latest: str) -> audit.Binary:
    return audit.Binary("x", pinned, latest, "src")


def _vuln(severity: str) -> audit.Vulnerability:
    return audit.Vulnerability("python", "p", "1", "GHSA-x", severity, "2", "s")


def test_issue_is_actionable_on_high_unknown_or_a_behind_binary_only() -> None:
    current = [_binary("1.0", "1.0")]
    assert not audit.is_actionable([_vuln("moderate"), _vuln("low")], current)
    assert audit.is_actionable([_vuln("high")], current)
    assert audit.is_actionable([_vuln("unknown")], current)
    assert audit.is_actionable([], [_binary("1.0", "1.1")])


def test_bare_stdlib_script_help_requires_no_repository_or_site_imports(tmp_path: Path) -> None:
    script = Path(audit.__file__).resolve()
    env = {
        key: value
        for key, value in os.environ.items()
        if key != "PYTHONPATH" and not key.startswith("MEIVA_")
    }
    result = run_bounded(
        [sys.executable, "-S", str(script), "--help"],
        timeout=10,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "Weekly dependency audit report" in result.stdout
    assert "--github-output" in result.stdout


@pytest.mark.parametrize(
    ("entry_overrides", "osv_record", "expected_advisory", "expected_fix", "expected_summary"),
    [
        (
            {
                "summary": None,
                "description": "### Summary\r\n\r\nPillow\xa0heap\toverflow in decoder.\r\nSecond line.",
                "link": "https://github.com/python-pillow/Pillow/releases/tag/13.0.0",
            },
            {"database_specific": {"severity": "CRITICAL"}},
            "PYSEC-2026-4330",
            "13.0.0",
            "Pillow heap overflow in decoder.",
        ),
        (
            {
                "display_id": None,
                "aliases": None,
                "fix_versions": None,
                "summary": None,
                "description": None,
                "link": None,
            },
            None,
            "PYSEC-2026-4326",
            "none",
            "PYSEC-2026-4326",
        ),
    ],
    ids=[
        "null-summary-uses-description-skipping-heading",
        "advisory-id-fallback-with-null-optionals",
    ],
)
def test_python_summary_and_optional_fields_degrade_cleanly(
    entry_overrides: dict[str, object],
    osv_record: dict[str, object] | None,
    expected_advisory: str,
    expected_fix: str,
    expected_summary: str,
) -> None:
    base_entry: dict[str, object] = {
        "dependency": {"name": "pillow", "version": "12.3.0"},
        "id": "PYSEC-2026-4326",
        "display_id": "PYSEC-2026-4330",
        "aliases": ["GHSA-test"],
        "summary": "present",
        "fix_versions": ["13.0.0", " ", None],
    }
    base_entry.update(entry_overrides)

    def fetch(_url: str) -> object:
        if osv_record is None:
            raise urllib.error.URLError("offline")
        return osv_record

    (found,) = audit.python_vulnerabilities({"vulnerabilities": [base_entry]}, fetch)
    assert found.advisory == expected_advisory
    assert found.fix == expected_fix
    assert found.summary == expected_summary


def test_osv_lookup_tolerates_malformed_payloads_and_caches_duplicate_ids() -> None:
    seen: list[str] = []

    def fetch(url: str) -> object:
        seen.append(url)
        if url.endswith("PYSEC-bad"):
            raise ValueError("truncated JSON")
        return {"database_specific": {"severity": " HIGH "}}

    entry = {
        "dependency": {"name": "pkg", "version": "1.0.0"},
        "id": "PYSEC-bad",
        "display_id": "PYSEC-bad",
        "aliases": ["GHSA-ok", "GHSA-ok"],
        "summary": "ok",
        "fix_versions": [],
    }
    first, second = audit.python_vulnerabilities({"vulnerabilities": [entry, entry]}, fetch)
    assert first.severity == second.severity == "high"
    assert seen == [
        "https://api.osv.dev/v1/vulns/PYSEC-bad",
        "https://api.osv.dev/v1/vulns/GHSA-ok",
    ]


@pytest.mark.parametrize(
    ("payload", "expected_exc"),
    [
        ({}, TypeError),
        (
            {
                "vulnerabilities": [
                    {"dependency": {"name": " ", "version": "1"}, "id": "GHSA-1", "summary": "x"}
                ]
            },
            ValueError,
        ),
    ],
)
def test_python_vulnerabilities_rejects_corrupt_types(
    payload: dict[str, object], expected_exc: type[Exception]
) -> None:
    with pytest.raises(expected_exc):
        _ = audit.python_vulnerabilities(payload, _osv("HIGH"))


def test_pnpm_vulnerabilities_handles_nullable_fields_and_escapes_table_pipes() -> None:
    pnpm_json: dict[str, object] = {
        "advisories": {
            "1099": {
                "id": 1099,
                "module_name": "qs",
                "severity": None,
                "github_advisory_id": None,
                "title": None,
                "overview": "### Overview\r\nPrototype | pollution\tin merge\r\nDetails",
                "url": None,
                "vulnerable_versions": "<2.0.5",
                "patched_versions": ">=1.2.3 <2.0.0 || >=2.0.5",
                "findings": None,
            }
        }
    }
    (found,) = audit.pnpm_vulnerabilities(pnpm_json)
    assert (found.advisory, found.severity, found.version) == ("1099", "unknown", "<2.0.5")
    assert found.fix == ">=1.2.3 <2.0.0 || >=2.0.5"
    assert found.summary == "Prototype | pollution in merge"
    rendered = audit.render([found], [])
    assert ">=1.2.3 <2.0.0 \\|\\| >=2.0.5" in rendered
    assert "Prototype \\| pollution in merge" in rendered


@pytest.mark.parametrize(
    ("advisory_override", "expected_exc"),
    [
        ({"module_name": None}, TypeError),
    ],
)
def test_pnpm_vulnerabilities_rejects_corrupt_field_types(
    advisory_override: dict[str, object], expected_exc: type[Exception]
) -> None:
    entry: dict[str, object] = {
        "id": 1001,
        "module_name": "next",
        "severity": "high",
        "github_advisory_id": "GHSA-next",
        "title": "ok",
        "vulnerable_versions": "<1.0.0",
        "patched_versions": ">=1.0.0",
        "findings": [],
    }
    entry.update(advisory_override)
    with pytest.raises(expected_exc):
        _ = audit.pnpm_vulnerabilities({"advisories": {"1001": entry}})
