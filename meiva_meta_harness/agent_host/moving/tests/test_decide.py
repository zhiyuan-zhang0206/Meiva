from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from base.lm.harness.claude.transcript.window import project_record_path
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.moving.decide import (
    source_refusal,
    target_refusal,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT

_OTHER = UUID(int=2)
_HOME = Path("/home/one/.meiva")


def _refusal(*, workspace: Path = _HOME / "ws" / "a", runner: Runner = Runner.HOST,
             others: dict[UUID, Path] | None = None, harnesses: tuple[str, ...] = (),
             target: str = "beta") -> str | None:  # fmt: skip
    entry = AgentConfig(agent=AGENT, workspace=workspace, activate=True, runner=runner)
    return source_refusal(
        entry,
        target=target,
        here="alpha",
        known_hosts=("alpha", "beta"),
        meiva_home=_HOME,
        workspaces=others or {},
        harnesses=harnesses,
    )


def test_an_agent_this_host_runs_in_its_own_workspace_can_move() -> None:
    assert _refusal(others={_OTHER: _HOME / "ws" / "ab"}) is None


@pytest.mark.parametrize(
    ("refusal", "said"),
    [
        (_refusal(target="alpha"), "not another Host"),
        (_refusal(target="gamma"), "not another Host"),
        (_refusal(runner=Runner.BRIDGE), "attached or cloud"),
        (_refusal(harnesses=(Harness.ANTIGRAVITY.value,)), "Antigravity"),
        (_refusal(workspace=Path("/home/one/project")), "not inside"),
        (_refusal(workspace=_HOME), "not inside"),
        (_refusal(others={_OTHER: _HOME / "ws" / "a"}), str(_OTHER)),
        (_refusal(others={_OTHER: _HOME / "ws"}), str(_OTHER)),
        (_refusal(others={_OTHER: _HOME / "ws" / "a" / "b"}), str(_OTHER)),
        # Claude Code keeps the sessions of both in `projects/…-ws-a-b`.
        (_refusal(workspace=_HOME / "ws" / "a_b", others={_OTHER: _HOME / "ws" / "a-b"}), "Claude"),
    ],
)
def test_what_keeps_an_agent_here(refusal: str | None, said: str) -> None:
    assert refusal is not None and said in refusal


@pytest.mark.parametrize(
    ("present", "commit", "installed", "free", "said"),
    [
        (True, "a", True, 100, "already"),
        (False, "b", True, 100, "different versions"),
        (False, "a", False, 100, "no codex CLI"),
        (False, "a", True, 10, "bytes free"),
    ],
)
def test_what_the_target_refuses(
    present: bool, commit: str, installed: bool, free: int, said: str
) -> None:
    refusal = target_refusal(
        present=present,
        commit=commit,
        source_commit="a",
        harness=Harness.CODEX,
        installed=installed,
        free_bytes=free,
        size_bytes=50,
    )
    assert refusal is not None and said in refusal


def test_claude_records_go_by_the_workspace_path_of_the_target() -> None:
    # Hosts keep their homes at different paths, so the record directory is named there anew.
    target = project_record_path(Path("/home/two/.claude"), Path("/home/two/.meiva/ws/a"), "_")
    assert target.parent == Path("/home/two/.claude/projects/-home-two--meiva-ws-a")
