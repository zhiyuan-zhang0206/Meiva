import sys
from hashlib import sha256
from pathlib import Path

import pytest

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.lm.harness.delivery import HarnessInput
from services.agent_runner.agent_host.invocation.provider.agy_record import (
    AgyOwnerRecord,
    AgyOwnerRecordError,
    AgyReplyWitness,
    agy_owner_record_path,
    prove_agy_owner_turn,
    read_agy_owner_reply,
)
from services.agent_runner.agent_host.invocation.provider.owner_turn import (
    OwnerHarnessConfig,
    run_owner_turn,
)


async def _run(
    config: OwnerHarnessConfig, key: str, text: str, resume: str | None = None
) -> AgyOwnerRecord:
    result = await run_owner_turn(
        config, HarnessInput.of(key, text), resume=resume, timeout_seconds=8, clock=system_clock()
    )
    assert result.status == "completed" and result.session_id and result.agy_reply, result
    return prove_agy_owner_turn(config.provider_home, result.session_id, key, result.agy_reply)


async def test_antigravity_owner_pins_reply_bytes_across_a_new_process(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    workspace, home = root / "work", root / "provider"
    workspace.mkdir()
    home.mkdir()
    source = Path(__file__).with_name("owner_agy_cli.py")
    executable = root / "agy"
    _ = executable.write_text(f"#!{sys.executable}\n" + source.read_text(encoding="utf-8"))
    executable.chmod(0o700)
    config = OwnerHarnessConfig(
        Harness.ANTIGRAVITY, workspace, {"HOME": str(root)}, executable, home
    )
    first = await _run(config, "input-one", "same repeated text")
    second = await _run(config, "input-two", "same repeated text", first.session_id)
    assert first.turn_id != second.turn_id
    assert first.session_id == second.session_id
    assert read_agy_owner_reply(home, first) == "reply 1: same repeated text"
    assert read_agy_owner_reply(home, second) == "reply 2: same repeated text"
    assert len(set((home / "launches").read_text().splitlines())) == 2
    offset = int(second.turn_id.removeprefix("agy:"))
    witness = AgyReplyWitness(offset, sha256(b"reply 2: same repeated text").hexdigest())
    with pytest.raises(AgyOwnerRecordError, match="one native input"):
        _ = prove_agy_owner_turn(home, second.session_id, "input-one", witness)
    with pytest.raises(AgyOwnerRecordError, match="completed ACP reply"):
        _ = prove_agy_owner_turn(
            home, second.session_id, "input-two", AgyReplyWitness(offset, "0" * 64)
        )
    path = agy_owner_record_path(home, first.session_id)
    _ = path.write_bytes(path.read_bytes().replace(b"reply 2", b"reply x"))
    with pytest.raises(AgyOwnerRecordError, match="sealed span"):
        _ = read_agy_owner_reply(home, second)
