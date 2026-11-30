# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from base.agents.history.transcript_timeline.record.fork_floor import (
    fork_floor_path,
    read_fork_floor,
)
from base.agents.history.transcript_timeline.record.harness import session_file
from base.api_contracts.agent_contract import Harness
from base.lm.harness.antigravity.timing_store import timing_path
from base.lm.harness.antigravity.transcript.input_store import inputs_path
from base.lm.harness.antigravity.transcript.snapshot import transcript_path
from base.lm.harness.delivery import home_in
from base.lm.harness.registry import SessionRecord


@dataclass(frozen=True, slots=True)
class LocalSessionSources:
    record: Path
    timing: Path | None
    input_ledger: Path | None
    fork_floor: int | None
    fork_floor_ref: Path | None


def locate_session(
    record: SessionRecord, *, environ: Mapping[str, str], meiva_home: Path
) -> LocalSessionSources | None:
    harness = Harness(record.harness)
    if harness is Harness.MEIVA:
        return None
    session_id = record.session_id
    validate_session_id(session_id)
    main = (
        transcript_path(session_id, home=Path(home_in(environ)))
        if harness is Harness.ANTIGRAVITY
        else session_file(harness, environ, Path(record.cwd), session_id)
    )
    if main is None:
        return None
    if not main.is_absolute():
        raise ValueError("the resolved provider record locator must be absolute")
    floor_path = fork_floor_path(meiva_home, record.agent_id, harness)
    floor = read_fork_floor(floor_path, session_id=session_id)
    agy = harness is Harness.ANTIGRAVITY
    return LocalSessionSources(
        main,
        timing_path(main) if agy else None,
        inputs_path(main) if agy else None,
        floor,
        floor_path if floor is not None else None,
    )


def validate_session_id(session_id: str) -> None:
    if (
        not session_id
        or session_id in {".", ".."}
        or any(character in session_id for character in "/\\*?[]\x00")
    ):
        raise ValueError("the provider session ID is not a safe path component")
