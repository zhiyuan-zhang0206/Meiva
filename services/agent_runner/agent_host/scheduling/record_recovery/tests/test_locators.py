from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from base.agents.history.transcript_timeline.record.fork_floor import (
    fork_floor_path,
    write_fork_floor,
)
from base.lm.harness.registry import SessionRecord
from services.agent_runner.agent_host.scheduling.record_recovery.locators import locate_session


def test_locator_uses_the_provider_record_and_pins_only_its_own_fork_floor(
    tmp_path: Path,
) -> None:
    native = tmp_path / "native"
    meiva_home = tmp_path / "meiva"
    main = native / ".gemini/antigravity-cli/brain/thread/.system_generated/logs/transcript.jsonl"
    main.parent.mkdir(parents=True)
    _ = main.write_bytes(b'{"type":"old context"}\n')
    record = SessionRecord(
        agent_id=1,
        session_id="thread",
        cwd=str(tmp_path),
        model="m",
        created_at="",
        updated_at="",
        harness="antigravity",
        generation=2,
    )
    floor_path = fork_floor_path(meiva_home, record.agent_id, record.harness)
    write_fork_floor(floor_path, session_id="other-thread", floor=8)

    found = locate_session(record, environ={"HOME": str(native)}, meiva_home=meiva_home)
    assert found is not None
    assert found.record == main
    assert found.timing == main.with_name("meiva-thinking-timing.json")
    assert found.input_ledger == main.with_name("meiva-inputs.jsonl")
    assert found.fork_floor is None and found.fork_floor_ref is None

    write_fork_floor(floor_path, session_id=record.session_id, floor=22)
    fork = locate_session(record, environ={"HOME": str(native)}, meiva_home=meiva_home)
    assert fork is not None
    assert fork.fork_floor == 22 and fork.fork_floor_ref == floor_path
    assert (
        locate_session(
            replace(record, session_id="absent"),
            environ={"HOME": str(native)},
            meiva_home=meiva_home,
        )
        is None
    )
