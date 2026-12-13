from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError

from base.api_contracts.agent_contract import Harness
from services.agent_runner.agent_host.invocation.owner_native_stop import has_native_admission
from services.agent_runner.agent_host.invocation.owner_turn_store import (
    has_turn_schema,
    latest_completed,
    latest_turn,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerTurnResult
from services.agent_runner.agent_host.invocation.provider.agy_record import (
    AgyOwnerRecord,
    read_agy_owner_reply,
)
from services.agent_runner.agent_host.invocation.provider.claude_record import (
    ClaudeOwnerRecord,
    read_owner_reply,
)
from services.agent_runner.agent_host.invocation.provider.codex_record import (
    CodexOwnerRecord,
    read_codex_owner_reply,
)

from .config import AgentConfig, NodeConfig, require_external_directory
from .history import verified_native_import_checkpoint


class ResumeEvidenceError(ValueError): ...


def verify_startup_session(
    connection: Connection | None,
    entry: AgentConfig,
    config: NodeConfig,
    *,
    home: Path,
    agent_directory: Path,
    euid: int | None,
) -> None:
    try:
        if entry.native is not None and entry.migration_receipt_sha256 is not None:
            _verify_native_import_session(
                connection,
                entry,
                config,
                home=home,
                agent_directory=agent_directory,
                euid=euid,
            )
            return
        if connection is not None:
            if entry.native is not None:
                _require_local_native_checkpoints(connection)
            _verify_existing_session(connection, entry, config, home=home)
    except (OSError, RuntimeError, SQLiteError, ValueError) as exc:
        raise ResumeEvidenceError(str(exc)) from exc


def _require_local_native_checkpoints(conn: Connection) -> None:
    if conn.execute("""
        SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'legacy_offline_scope'
    """).fetchone():
        raise ResumeEvidenceError("unbound Native execution requires a separate live database")
    if (
        not conn.execute("""
        SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'native_checkpoints'
    """).fetchone()
        or not conn.execute("SELECT 1 FROM native_checkpoints LIMIT 1").fetchone()
    ):
        return
    latest = (latest_completed(conn) or latest_turn(conn)) if has_turn_schema(conn) else None
    if latest is None or not has_native_admission(conn, latest.inbox_id):
        raise ResumeEvidenceError("Native checkpoints lack a local owner admission")


def _verify_native_import_session(
    connection: Connection | None,
    entry: AgentConfig,
    config: NodeConfig,
    *,
    home: Path,
    agent_directory: Path,
    euid: int | None,
) -> None:
    from services.agent_runner.agent_host.invocation.owner_native import native_import_head_digest

    native, pin = entry.native, entry.migration_receipt_sha256
    if connection is None or native is None or pin is None or euid is None:
        raise ResumeEvidenceError("Native import requires its committed owner snapshot")
    if _has_legacy_external_session(connection):
        raise ResumeEvidenceError("Native import conflicts with an external resume binding")
    checkpoint, expected = verified_native_import_checkpoint(
        connection,
        agent_directory,
        entry.agent,
        entry.chain(),
        pin,
        thread_id=native.thread_id,
        euid=euid,
    )
    previous = _previous_session(connection)
    if previous is not None:
        _verify_completed(previous, entry, config, home=home, connection=connection)
    elif native_import_head_digest(connection, native.thread_id, checkpoint) != expected:
        raise ResumeEvidenceError("Native checkpoint differs from its migration receipt")


def _verify_existing_session(
    connection: Connection, entry: AgentConfig, config: NodeConfig, *, home: Path
) -> None:
    previous = _previous_session(connection)
    if previous is not None:
        _verify_completed(previous, entry, config, home=home, connection=connection)
    elif _has_legacy_external_session(connection):
        raise ResumeEvidenceError("Archived provider sessions require a fresh Agent birth")


def _has_legacy_external_session(connection: Connection) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' "
            "AND name IN ('owner_forward_resume', 'owner_resume_provider') LIMIT 1"
        ).fetchone()
        is not None
    )


def _previous_session(connection: Connection) -> OwnerTurnResult | None:
    record = latest_completed(connection) if has_turn_schema(connection) else None
    return None if record is None else record.result


def _record_paths(entry: AgentConfig, config: NodeConfig, *, home: Path) -> tuple[Path, Path]:
    _, provider = config.provider_for(entry)
    return (
        require_external_directory(entry.workspace, home=home),
        require_external_directory(provider, home=home),
    )


def _verify_completed(
    result: OwnerTurnResult,
    entry: AgentConfig,
    config: NodeConfig,
    *,
    home: Path,
    connection: Connection,
) -> None:
    if result.harness != entry.harness.value:
        raise ResumeEvidenceError("configured harness conflicts with the completed provider turn")
    if entry.native is not None:
        from services.agent_runner.agent_host.invocation.owner_native import (
            verify_native_owner_checkpoint,
        )

        if result.session_id != str(entry.native.thread_id):
            raise ResumeEvidenceError(
                "configured Native thread differs from its committed owner turn"
            )
        verify_native_owner_checkpoint(connection, result)
        return
    workspace, provider = _record_paths(entry, config, home=home)
    if entry.harness is Harness.CLAUDE_CODE:
        claude = ClaudeOwnerRecord.model_validate_json(result.evidence_ref)
        if (claude.session_id, claude.turn_id) != (result.session_id, result.provider_turn_id):
            raise ResumeEvidenceError("completed Claude turn disagrees with its provider evidence")
        _ = read_owner_reply(provider, workspace, claude)
    elif entry.harness is Harness.ANTIGRAVITY:
        agy = AgyOwnerRecord.model_validate_json(result.evidence_ref)
        if (agy.session_id, agy.turn_id, agy.provider_status) != (
            result.session_id,
            result.provider_turn_id,
            result.provider_status,
        ):
            raise ResumeEvidenceError(
                "completed Antigravity turn disagrees with its provider evidence"
            )
        _ = read_agy_owner_reply(provider, agy)
    else:
        codex = CodexOwnerRecord.model_validate_json(result.evidence_ref)
        if (codex.session_id, codex.turn_id) != (result.session_id, result.provider_turn_id):
            raise ResumeEvidenceError("completed Codex turn disagrees with its provider evidence")
        _ = read_codex_owner_reply(provider, codex)
