import sys
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.lm.harness.delivery import HarnessInput
from services.agent_runner.agent_host.invocation.provider.agy_record import (
    AgyOwnerRecord,
    AgyOwnerRecordError,
    agy_owner_record_path,
    prove_agy_owner_turn,
    read_agy_owner_reply,
)
from services.agent_runner.agent_host.invocation.provider.owner_turn import (
    OwnerHarnessConfig,
    run_owner_turn,
)


def _fixture_config(workspace: Path, home: Path) -> OwnerHarnessConfig:
    executable = home / "agy"
    fixture = Path(__file__).with_name("owner_agy_cli.py").read_text(encoding="utf-8")
    _ = executable.write_text(f"#!{sys.executable}\n{fixture}")
    executable.chmod(0o700)
    return OwnerHarnessConfig(Harness.ANTIGRAVITY, workspace, {"HOME": str(home)}, executable, home)


async def _run(
    config: OwnerHarnessConfig, key: str, text: str, resume: str | None = None
) -> AgyOwnerRecord:
    result = await run_owner_turn(
        config, HarnessInput.of(key, text), resume=resume, timeout_seconds=8, clock=system_clock()
    )
    assert result.status == "completed" and result.session_id, result
    assert result.agy_projection and result.agy_stop_reason, result
    return prove_agy_owner_turn(
        config.provider_home, result.session_id, key, result.agy_projection, result.agy_stop_reason
    )


async def test_antigravity_owner_pins_reply_bytes_across_a_new_process(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    workspace, home = root / "work", root / "provider"
    workspace.mkdir()
    home.mkdir()
    config = _fixture_config(workspace, home)
    first = await _run(config, "input-one", "same repeated text")
    second = await _run(config, "input-two", "same repeated text", first.session_id)
    assert first.turn_id != second.turn_id
    assert first.session_id == second.session_id
    assert read_agy_owner_reply(home, first) == "reply 1: same repeated text"
    assert read_agy_owner_reply(home, second) == "reply 2: same repeated text"
    assert len(set((home / "launches").read_text().splitlines())) == 2
    path = agy_owner_record_path(home, first.session_id)
    previous_bytes = path.read_bytes()[first.start : first.end]
    old = AgyOwnerRecord(
        session_id=first.session_id,
        turn_id=first.turn_id,
        start=first.start,
        end=first.end,
        digest=sha256(previous_bytes).hexdigest(),
    )
    assert read_agy_owner_reply(home, old) == "reply 1: same repeated text"
    _ = path.write_bytes(path.read_bytes().replace(b"reply 2", b"reply x"))
    with pytest.raises(AgyOwnerRecordError, match="sealed span"):
        _ = read_agy_owner_reply(home, second)


async def test_antigravity_owner_requires_current_projection_and_seals_multi_step_turn(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    (root / "multi-step").touch()
    (root / "refuse").touch()
    config = _fixture_config(root, root)
    result = await run_owner_turn(
        config,
        HarnessInput.of("input-one", "fixture text"),
        resume=None,
        timeout_seconds=8,
        clock=system_clock(),
    )
    witness = result.agy_projection
    assert result.status == "completed" and result.session_id and witness, result
    assert result.agy_stop_reason == "refusal"
    verified = prove_agy_owner_turn(root, result.session_id, "input-one", witness, "refusal")
    assert verified.provider_status == "refused"
    assert len(verified.planner_offsets) == 2
    assert (
        read_agy_owner_reply(root, verified) == "intermediate planner step\nreply 1: fixture text"
    )

    with pytest.raises(AgyOwnerRecordError, match="unique current input"):
        _ = prove_agy_owner_turn(root, result.session_id, "another-input", witness, "refusal")
    position, _digest = witness.planner_rows[-1]
    wrong = replace(witness, planner_rows=(*witness.planner_rows[:-1], (position, "0" * 64)))
    with pytest.raises(AgyOwnerRecordError, match="completed ACP projection"):
        _ = prove_agy_owner_turn(root, result.session_id, "input-one", wrong, "refusal")


@pytest.mark.parametrize(
    ("scenario", "status", "text"),
    [("blank", None, ""), ("reject-tool", "permission_denied", "reply 1: fixture text")],
)
async def test_antigravity_owner_settles_proven_non_reply_or_tool_denial(
    tmp_path: Path, scenario: str, status: str | None, text: str
) -> None:
    root = tmp_path.resolve()
    (root / scenario).touch()
    result = await _run(_fixture_config(root, root), "input-one", "fixture text")
    assert result.provider_status == status
    assert read_agy_owner_reply(root, result) == text
