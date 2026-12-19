from __future__ import annotations

from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.agents.inbox.sqlite_store import read_inbound_fact
from base.agents.runtime_events.host_provider_writer import provider_writer_pending
from base.clock import utc_now
from base.db.sqlite.write import read_transaction
from services.agent_runner.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    verify_external_turn,
)
from services.agent_runner.agent_host.invocation.host_local import (
    ExternalHarnessHandoff,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    ProjectedTurn,
    ProjectedTurnResult,
    ProjectedTurnStatus,
)
from services.agent_runner.agent_host.invocation.settlement.projection_store import (
    latest_projected_turn,
    read_projected_turn_for_inbox,
    read_projected_turn_inputs,
)
from services.meiva_harness.record import (
    HARNESS_DB_FILENAME,
    CheckpointReference,
    read_harness_result,
)

from ..config import AgentConfig, HostConfig, require_external_directory
from ..provider_settings import resolved_external_handoff


class ResumeEvidenceError(ValueError): ...


def verify_startup_session(
    connection: Connection | None,
    entry: AgentConfig,
    config: HostConfig,
    *,
    home: Path,
    user_home: Path,
) -> None:
    harness_db = home / "state" / "agents" / str(entry.agent) / HARNESS_DB_FILENAME
    try:
        if connection is not None:
            _verify_existing_session(
                connection,
                entry,
                config,
                home=home,
                user_home=user_home,
                harness_db=harness_db,
            )
        elif entry.external_handoff is not None:
            raise ResumeEvidenceError("An external handoff requires its committed Host journal")
    except (OSError, RuntimeError, SQLiteError, ValueError) as exc:
        raise ResumeEvidenceError(str(exc)) from exc


def _verify_existing_session(
    connection: Connection,
    entry: AgentConfig,
    config: HostConfig,
    *,
    home: Path,
    user_home: Path,
    harness_db: Path,
) -> None:
    if entry.external_handoff is not None:
        _verify_external_handoff(
            connection,
            entry,
            config,
            home=home,
            user_home=user_home,
            harness_db=harness_db,
        )
        return
    previous = latest_projected_turn(connection)
    if previous is not None:
        _verify_completed(
            connection,
            previous,
            entry,
            config,
            home=home,
            user_home=user_home,
            harness_db=harness_db,
        )


def _verify_external_handoff(
    connection: Connection,
    entry: AgentConfig,
    config: HostConfig,
    *,
    home: Path,
    user_home: Path,
    harness_db: Path,
) -> None:
    handoff = resolved_external_handoff(config, home, entry, user_home=user_home)
    if handoff is None or handoff.from_provider_home is None:
        raise ResumeEvidenceError("The external handoff lacks a local source journal")
    anchor = _verified_handoff_anchor(connection, entry.agent, handoff)
    previous = latest_projected_turn(connection)
    if previous is not None and previous.turn_key == anchor.turn_key:
        if provider_writer_pending(connection):
            raise ResumeEvidenceError("The external handoff still has a retained provider writer")
        workspace = require_external_directory(entry.workspace, home=home)
        source = ExternalRecordSource(handoff.from_harness, handoff.from_provider_home, workspace)
        verify_external_turn(
            connection,
            source,
            session_id=anchor.result.session_id,
            turn_key=anchor.turn_key,
            now=utc_now(),
        )
        return
    if previous is None:
        raise ResumeEvidenceError("The external handoff is not on the current provider boundary")
    previous_inputs = read_projected_turn_inputs(connection, previous.turn_key)
    if not previous_inputs or max(previous_inputs) <= handoff.inbox_id:
        raise ResumeEvidenceError("The external handoff is not on the current provider boundary")
    _verify_completed(
        connection,
        previous,
        entry,
        config,
        home=home,
        user_home=user_home,
        harness_db=harness_db,
    )


def _verified_handoff_anchor(
    connection: Connection, agent: UUID, handoff: ExternalHarnessHandoff
) -> ProjectedTurn:
    anchor = read_projected_turn_for_inbox(connection, handoff.inbox_id)
    fact = read_inbound_fact(connection, agent, handoff.inbox_id)
    if (
        anchor is None
        or fact is None
        or anchor.status is not ProjectedTurnStatus.COMPLETED
        or handoff.inbox_id not in read_projected_turn_inputs(connection, anchor.turn_key)
        or not handoff.matches_result(anchor.result)
    ):
        raise ResumeEvidenceError(
            "The external handoff source turn does not match its committed proof"
        )
    return anchor


def _record_paths(
    entry: AgentConfig, config: HostConfig, *, home: Path, user_home: Path
) -> tuple[Path, Path]:
    _, provider = config.provider_for(entry, user_home=user_home)
    return (
        require_external_directory(entry.workspace, home=home),
        require_external_directory(provider, home=home, allow_parent_of_home=True),
    )


def _verify_completed(
    connection: Connection,
    turn: ProjectedTurn,
    entry: AgentConfig,
    config: HostConfig,
    *,
    home: Path,
    user_home: Path,
    harness_db: Path,
) -> None:
    result = turn.result
    if result.harness != entry.harness.value:
        raise ResumeEvidenceError("configured harness conflicts with the completed provider turn")
    if entry.meiva_harness is not None and result.session_id != str(entry.meiva_harness.thread_id):
        raise ResumeEvidenceError(
            "configured Meiva Harness thread differs from its committed host turn"
        )
    if result.harness == "meiva":
        _verify_harness_result(
            connection,
            harness_db,
            result,
            turn.turn_key,
            expects_reply=turn.publication_id is not None,
        )
        return
    workspace, provider = _record_paths(entry, config, home=home, user_home=user_home)
    source = ExternalRecordSource(result.harness, provider, workspace)
    verify_external_turn(
        connection,
        source,
        session_id=result.session_id,
        turn_key=turn.turn_key,
        now=utc_now(),
    )


def _verify_harness_result(
    connection: Connection,
    harness_db: Path,
    result: ProjectedTurnResult,
    turn_key: str,
    *,
    expects_reply: bool,
) -> None:
    if result.harness != "meiva" or result.checkpoint_id is None:
        raise ResumeEvidenceError("Meiva harness resume requires a Meiva harness result")
    if not harness_db.is_file():
        raise ResumeEvidenceError("Meiva harness database is missing")
    inputs = read_projected_turn_inputs(connection, turn_key)
    if not inputs:
        raise ResumeEvidenceError("Meiva harness turn has no projected inbox inputs")
    verified = False
    try:
        with read_transaction(harness_db, timeout_s=5.0) as conn:
            for inbox_id in reversed(inputs):
                reference = CheckpointReference(
                    checkpoint_id=result.checkpoint_id, inbox_id=inbox_id
                )
                try:
                    _, reply = read_harness_result(
                        conn,
                        session_id=result.session_id,
                        provider_turn_id=result.provider_turn_id,
                        evidence_ref=reference.model_dump_json(),
                    )
                except (OSError, SQLiteError, ValueError):
                    continue
                if reply is not None or not expects_reply:
                    verified = True
                    break
    except (OSError, SQLiteError, ValueError) as error:
        raise ResumeEvidenceError(f"Meiva harness record cannot be verified: {error}") from error
    if not verified:
        raise ResumeEvidenceError("Meiva harness result does not match its checkpoint reply")
