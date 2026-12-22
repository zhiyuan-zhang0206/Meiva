from __future__ import annotations

from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError

from base.clock import utc_now
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    verify_external_turn,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnStatus,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    latest_projected_turn,
)

from ..config import AgentConfig, HostConfig, require_external_directory


class ResumeEvidenceError(ValueError): ...


def verify_startup_session(
    connection: Connection | None,
    entry: AgentConfig,
    config: HostConfig,
    *,
    home: Path,
    user_home: Path,
    switched: bool = False,
) -> None:
    try:
        if connection is not None:
            _verify_existing_session(
                connection,
                entry,
                config,
                home=home,
                user_home=user_home,
                switched=switched,
            )
    except (OSError, RuntimeError, SQLiteError, ValueError) as exc:
        raise ResumeEvidenceError(str(exc)) from exc


def _verify_existing_session(
    connection: Connection,
    entry: AgentConfig,
    config: HostConfig,
    *,
    home: Path,
    user_home: Path,
    switched: bool,
) -> None:
    anchor = _resume_anchor(connection, entry, switched=switched)
    if anchor is not None:
        _verify_completed(
            connection,
            anchor,
            entry,
            config,
            home=home,
            user_home=user_home,
        )


def _resume_anchor(
    connection: Connection, entry: AgentConfig, *, switched: bool
) -> ProjectedTurn | None:
    """The latest completed turn: the only kind a provider record must still hold.

    A failed or interrupted turn may never have reached its provider record (a login
    error, an expired token, a refused request), so it stays in the timeline as history
    without anchoring the resume proof.

    A switched Agent resumes only its current harness's own session, so turns it left on
    another harness prove nothing. Without a switch such a turn is a mismatch to refuse.
    """
    return latest_projected_turn(
        connection,
        harness=entry.harness.value if switched else None,
        status=ProjectedTurnStatus.COMPLETED,
    )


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
