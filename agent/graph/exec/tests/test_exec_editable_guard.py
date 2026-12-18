from __future__ import annotations

from pathlib import Path

from agent.graph.exec._guard import inspection_refusal, violation_refusal
from agent.graph.exec._result import ExecChildError


def test_a_poisoned_install_names_its_records_and_forbids_a_retry(tmp_path: Path) -> None:
    poisoned_pth = tmp_path / "prod" / ".venv" / "_editable_impl_meiva.pth"
    violation = f"{poisoned_pth} names {str(tmp_path / 'deleted-worktree')!r}"

    refusal = violation_refusal((violation,))

    assert refusal is not None
    assert isinstance(refusal.exc, ExecChildError)
    assert refusal.exc.exc_type == "exec_editable_install_poisoned"
    assert violation in refusal.output
    assert "no child was started" in refusal.output
    assert "do not retry" in refusal.output.lower()


def test_a_healthy_install_is_not_refused() -> None:
    assert violation_refusal(()) is None


def test_an_inspection_failure_tells_the_agent_not_to_retry() -> None:
    refusal = inspection_refusal("site-packages is read-only")

    assert isinstance(refusal.exc, ExecChildError)
    assert refusal.exc.exc_type == "exec_editable_install_uninspectable"
    assert "site-packages is read-only" in refusal.output
    assert "do not retry" in refusal.output.lower()
