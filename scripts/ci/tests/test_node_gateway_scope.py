from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from scripts.ci import node_gateway_scope

_REPO_ROOT = Path(__file__).resolve().parents[3]
_WORKFLOW = yaml.safe_load((_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text())
_NODE_TEST = "tests/integration/browser_http/test_node_gateway_process.py"
_PACKAGE_NODE_TEST = "meiva_meta_harness/browser_http/tests/test_node_session.py"
_OTHER_TEST = "meiva_harness/lm/tests/test_catalog.py"


def _runs(**overrides: Any) -> bool:
    arguments: dict[str, Any] = {
        "backend": True,
        "mode": "enforce",
        "decision": "SELECTED",
        "selected": [_OTHER_TEST, _NODE_TEST],
    }
    return node_gateway_scope.runs_node_gateway(**{**arguments, **overrides})


@pytest.mark.parametrize("path", [_NODE_TEST, _PACKAGE_NODE_TEST])
def test_the_tests_the_job_runs_are_recognized(path: str) -> None:
    assert node_gateway_scope.is_node_gateway_test(path)


@pytest.mark.parametrize(
    "path",
    [
        _OTHER_TEST,
        "tests/integration/browser_http/node_fixture.py",
        "tests/integration/browser_http/test_consolidated_agent_host_process.py",
        "meiva_meta_harness/browser_http/tests/test_web_proxy.py",
    ],
)
def test_other_tests_are_not_the_jobs(path: str) -> None:
    assert not node_gateway_scope.is_node_gateway_test(path)


def test_a_selected_subset_that_holds_one_of_the_tests_runs_the_job() -> None:
    assert _runs()
    assert _runs(selected=[_PACKAGE_NODE_TEST])


def test_a_selected_subset_without_them_skips_the_job() -> None:
    assert not _runs(selected=[_OTHER_TEST])
    assert not _runs(selected=[])


def test_a_pull_request_without_backend_changes_skips_the_job() -> None:
    assert not _runs(backend=False)
    assert not _runs(backend=False, decision="", selected=[])


@pytest.mark.parametrize(
    "overrides",
    [{"decision": "FULL"}, {"decision": ""}, {"mode": "shadow"}, {"mode": ""}],
)
def test_a_selection_that_does_not_bound_the_change_keeps_the_job(
    overrides: dict[str, Any],
) -> None:
    assert _runs(selected=[], **overrides)


def test_the_cli_reads_the_selected_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    listing = tmp_path / "tests.txt"
    listing.write_text(f"{_OTHER_TEST}\n{_NODE_TEST}\n")
    base = ["--backend", "true", "--mode", "enforce", "--tests-file", str(listing)]
    assert node_gateway_scope.main([*base, "--decision", "SELECTED"]) == 0
    assert capsys.readouterr().out == "run=true\n"
    listing.write_text(f"{_OTHER_TEST}\n")
    assert node_gateway_scope.main([*base, "--decision", "SELECTED"]) == 0
    assert capsys.readouterr().out == "run=false\n"
    # A missing list with a selected decision cannot prove the tests are absent from the subset.
    listing.unlink()
    assert node_gateway_scope.main([*base, "--decision", "FULL"]) == 0
    assert capsys.readouterr().out == "run=true\n"


def test_the_workflow_job_runs_exactly_the_patterns() -> None:
    steps = cast("list[dict[str, Any]]", _WORKFLOW["jobs"]["e2e"]["steps"])
    command = next(step["run"] for step in steps if step.get("id") == "pytest-node")
    assert all(pattern in command.split() for pattern in node_gateway_scope.PATTERNS)
    named = [word for word in command.split() if word.endswith("test_node*.py")]
    assert sorted(named) == sorted(node_gateway_scope.PATTERNS)


def test_the_job_runs_on_a_pull_request_exactly_when_classification_says_so() -> None:
    job = _WORKFLOW["jobs"]["e2e"]
    condition = job["if"]
    assert "needs.classify.outputs.node_gateway == 'true'" in condition
    assert "github.event_name == 'pull_request'" in condition
    assert "needs.classify.outputs.decision == 'SELECTED'" in condition
    assert "needs.backend-static-tests.result" in str(_WORKFLOW["jobs"]["e2e-gate"])
    assert job["needs"] == ["classify"]
    outputs = _WORKFLOW["jobs"]["classify"]["outputs"]
    assert outputs["node_gateway"] == "${{ steps.node_gateway.outputs.run }}"
    steps = {step.get("id"): step for step in _WORKFLOW["jobs"]["classify"]["steps"]}
    decide = steps["node_gateway"]
    assert "github.event_name == 'pull_request'" in decide["if"]
    assert "steps.decide.outputs.broad == 'true'" in decide["if"]
    assert "scripts/ci/node_gateway_scope.py" in decide["run"]
