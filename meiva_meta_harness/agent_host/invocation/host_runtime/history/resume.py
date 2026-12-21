from __future__ import annotations

from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.clock import utc_now
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    verify_external_turn,
)
from meiva_meta_harness.agent_host.invocation.host_local import ExternalHarnessHandoff
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnStatus,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    latest_projected_turn,
    read_projected_turn_for_inbox,
    read_projected_turn_inputs,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact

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
    try:
        if connection is not None:
            _verify_existing_session(
                connection,
                entry,
                config,
                home=home,
                user_home=user_home,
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
) -> None:
    if entry.external_handoff is not None:
        _verify_external_handoff(
            connection,
            entry,
            config,
            home=home,
            user_home=user_home,
        )
        return
    anchor = _resume_anchor(connection)
    if anchor is not None:
        _verify_completed(
            connection,
            anchor,
            entry,
            config,
            home=home,
            user_home=user_home,
        )


def _verify_external_handoff(
    connection: Connection,
    entry: AgentConfig,
    config: HostConfig,
    *,
    home: Path,
    user_home: Path,
) -> None:
    handoff = resolved_external_handoff(config, home, entry, user_home=user_home)
    if handoff is None or handoff.from_provider_home is None:
        raise ResumeEvidenceError("The external handoff lacks a local source journal")
    anchor = _verified_handoff_anchor(connection, entry.agent, handoff)
    previous = _resume_anchor(connection)
    # The handoff anchor is itself completed, so it is the resume anchor until a later
    # completed turn supersedes it.
    if previous is None or previous.turn_key == anchor.turn_key:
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
    )


def _resume_anchor(connection: Connection) -> ProjectedTurn | None:
    """The latest completed turn: the only kind a provider record must still hold.

    A failed or interrupted turn may never have reached its provider record (a login
    error, an expired token, a refused request), so it stays in the timeline as history
    without anchoring the resume proof.
    """
    return latest_projected_turn(connection, status=ProjectedTurnStatus.COMPLETED)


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
) -> None:
    result = turn.result
    if result.harness != entry.harness.value:
        raise ResumeEvidenceError("configured harness conflicts with the completed provider turn")
    if entry.meiva_harness is not None and result.session_id != str(entry.meiva_harness.thread_id):
        raise ResumeEvidenceError(
            "configured Meiva Harness thread differs from its committed host turn"
        )
    if result.harness == "meiva":
        if turn.reply_item_id is not None and result.meiva_reply is None:
            raise ResumeEvidenceError("Projected Meiva Harness reply is missing")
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
