from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.agents.inbox.sqlite_store import read_inbound_fact
from base.agents.runtime_events.host_provider_writer import provider_writer_pending
from base.api_contracts.agent_contract import Harness
from base.db.sqlite.write import read_transaction
from services.agent_runner.agent_host.invocation.external.host_record import (
    read_external_reply_blocks,
)
from services.agent_runner.agent_host.invocation.host_local import (
    ExternalHarnessHandoff,
)
from services.agent_runner.agent_host.invocation.host_turn_store import (
    has_turn_schema,
    latest_completed,
    read_turn,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnRecord,
    HostTurnResult,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.agy_record import (
    AgyHostRecord,
    read_agy_host_reply,
)
from services.agent_runner.agent_host.invocation.provider.claude_record import (
    ClaudeHostRecord,
    read_host_reply,
)
from services.agent_runner.agent_host.invocation.provider.codex_record import (
    CodexHostRecord,
    read_codex_host_reply,
)
from services.meiva_harness.record import HARNESS_DB_FILENAME, read_harness_result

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
    previous = _previous_session(connection)
    if previous is not None:
        _verify_completed(
            previous,
            entry,
            config,
            home=home,
            user_home=user_home,
            harness_db=harness_db,
        )
    elif _has_legacy_external_session(connection):
        raise ResumeEvidenceError("Archived provider sessions require a fresh Agent birth")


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
    if handoff is None or handoff.from_provider_home is None or not has_turn_schema(connection):
        raise ResumeEvidenceError("The external handoff lacks a local source journal")
    anchor, source_result = _verified_handoff_anchor(connection, entry.agent, handoff)
    previous = latest_completed(connection)
    if previous == anchor:
        if provider_writer_pending(connection):
            raise ResumeEvidenceError("The external handoff still has a retained provider writer")
        workspace = require_external_directory(entry.workspace, home=home)
        _ = read_external_reply_blocks(handoff.from_provider_home, workspace, source_result)
        return
    if previous is None or previous.result is None or previous.inbox_id <= anchor.inbox_id:
        raise ResumeEvidenceError("The external handoff is not on the current provider boundary")
    _verify_completed(
        previous.result,
        entry,
        config,
        home=home,
        user_home=user_home,
        harness_db=harness_db,
    )


def _verified_handoff_anchor(
    connection: Connection, agent: UUID, handoff: ExternalHarnessHandoff
) -> tuple[HostTurnRecord, HostTurnResult]:
    anchor = read_turn(connection, handoff.inbox_id)
    fact = read_inbound_fact(connection, agent, handoff.inbox_id)
    if (
        anchor is None
        or fact is None
        or anchor.result is None
        or anchor.status is not HostTurnStatus.COMPLETED
        or not anchor.matches(fact.receipt)
        or not handoff.matches_result(anchor.result)
    ):
        raise ResumeEvidenceError(
            "The external handoff source turn does not match its committed proof"
        )
    return anchor, anchor.result


def _has_legacy_external_session(connection: Connection) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' "
            # domain-owner-ok: legacy forward resume table marker
            "AND name IN ('owner_forward_resume', 'host_resume_provider') LIMIT 1"
        ).fetchone()
        is not None
    )


def _previous_session(connection: Connection) -> HostTurnResult | None:
    record = latest_completed(connection) if has_turn_schema(connection) else None
    return None if record is None else record.result


def _record_paths(
    entry: AgentConfig, config: HostConfig, *, home: Path, user_home: Path
) -> tuple[Path, Path]:
    _, provider = config.provider_for(entry, user_home=user_home)
    return (
        require_external_directory(entry.workspace, home=home),
        require_external_directory(provider, home=home, allow_parent_of_home=True),
    )


def _verify_completed(
    result: HostTurnResult,
    entry: AgentConfig,
    config: HostConfig,
    *,
    home: Path,
    user_home: Path,
    harness_db: Path,
) -> None:
    if result.harness != entry.harness.value:
        raise ResumeEvidenceError("configured harness conflicts with the completed provider turn")
    if entry.meiva_harness is not None and result.session_id != str(entry.meiva_harness.thread_id):
        raise ResumeEvidenceError(
            "configured Meiva Harness thread differs from its committed host turn"
        )
    if result.harness == "meiva":
        _verify_harness_result(harness_db, result)
        return
    workspace, provider = _record_paths(entry, config, home=home, user_home=user_home)
    if entry.harness is Harness.CLAUDE_CODE:
        claude = ClaudeHostRecord.model_validate_json(result.evidence_ref)
        if (claude.session_id, claude.turn_id) != (result.session_id, result.provider_turn_id):
            raise ResumeEvidenceError("completed Claude turn disagrees with its provider evidence")
        _ = read_host_reply(provider, workspace, claude)
    elif entry.harness is Harness.ANTIGRAVITY:
        agy = AgyHostRecord.model_validate_json(result.evidence_ref)
        if (agy.session_id, agy.turn_id, agy.provider_status) != (
            result.session_id,
            result.provider_turn_id,
            result.provider_status,
        ):
            raise ResumeEvidenceError(
                "completed Antigravity turn disagrees with its provider evidence"
            )
        _ = read_agy_host_reply(provider, agy)
    else:
        codex = CodexHostRecord.model_validate_json(result.evidence_ref)
        if (codex.session_id, codex.turn_id) != (result.session_id, result.provider_turn_id):
            raise ResumeEvidenceError("completed Codex turn disagrees with its provider evidence")
        _ = read_codex_host_reply(provider, codex)


def _verify_harness_result(harness_db: Path, result: HostTurnResult) -> None:
    if result.harness != "meiva":
        raise ResumeEvidenceError("Meiva harness resume requires a Meiva harness result")
    if not harness_db.is_file():
        raise ResumeEvidenceError("Meiva harness database is missing")
    try:
        with read_transaction(harness_db, timeout_s=5.0) as conn:
            _, reply = read_harness_result(
                conn,
                session_id=result.session_id,
                provider_turn_id=result.provider_turn_id,
                evidence_ref=result.evidence_ref,
            )
    except (OSError, SQLiteError, ValueError) as error:
        raise ResumeEvidenceError(f"Meiva harness record cannot be verified: {error}") from error
    if result.reply_ref != (result.evidence_ref if reply is not None else None):
        raise ResumeEvidenceError("Meiva harness result does not match its checkpoint reply")
