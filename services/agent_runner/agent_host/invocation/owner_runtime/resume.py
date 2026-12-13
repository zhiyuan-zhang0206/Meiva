from itertools import chain
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.agents.history.transcript_timeline.sent import archived_sent_loader
from base.agents.runtime_events.owner_resume import read_provider_resume
from base.agents.runtime_events.provider_binding import (
    iter_record_binding_batches,
    read_record_binding_range,
    staged_record_binding_batches,
)
from base.api_contracts.agent_contract import Harness
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.codex.transcript.window import unique_resume_rollout
from services.agent_runner.agent_host.invocation.owner_native_stop import has_native_admission
from services.agent_runner.agent_host.invocation.owner_turn_store import (
    has_turn_schema,
    latest_completed,
    latest_turn,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerTurnResult
from services.agent_runner.agent_host.invocation.provider.agy_record import (
    AgyOwnerRecord,
    agy_owner_record_path,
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
from .forward_resume import verify_forward_resume
from .forward_resume_proof import ForwardResumeProof, read_forward_resume
from .history import verified_native_import_checkpoint


class ResumeEvidenceError(ValueError): ...


def verify_initial_session(
    connection: Connection | None,
    entry: AgentConfig,
    config: NodeConfig,
    *,
    home: Path,
    agent_directory: Path,
    euid: int | None,
) -> str | None:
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
            return None
        if connection is not None and entry.native is not None:
            _require_local_native_checkpoints(connection)
        return _verify_provider_initial_session(connection, entry, config, home=home)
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
    if (
        read_forward_resume(connection) is not None
        or read_provider_resume(connection, agent=entry.agent) is not None
    ):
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


def _verify_provider_initial_session(
    connection: Connection | None, entry: AgentConfig, config: NodeConfig, *, home: Path
) -> str | None:
    previous = _previous_session(connection) if connection is not None else None
    forward = read_forward_resume(connection) if connection is not None else None
    if forward is not None or entry.forward_resume_registry is not None:
        if connection is None or forward is None:
            raise ResumeEvidenceError("forward resume requires a staged signed frozen boundary")
        return _forward_session(connection, forward, previous, entry, config, home=home)
    if connection is not None and previous is not None:
        _match_hint(entry, previous.session_id)
        _verify_completed(previous, entry, config, home=home, connection=connection)
        return None
    selected = (
        read_provider_resume(connection, agent=entry.agent) if connection is not None else None
    )
    if selected is None or connection is None:
        _match_hint(entry, None)
        return None
    return _verify_imported(connection, selected, entry, config, home=home)


def _forward_session(
    connection: Connection,
    signed: tuple[ForwardResumeProof, bytes],
    previous: OwnerTurnResult | None,
    entry: AgentConfig,
    config: NodeConfig,
    *,
    home: Path,
) -> str | None:
    if read_provider_resume(connection, agent=entry.agent) is not None:
        raise ResumeEvidenceError("forward resume conflicts with a historical resume binding")
    session = verify_forward_resume(
        connection, signed, entry, config, home=home, previously_completed=previous is not None
    )
    _match_hint(entry, session)
    if previous is None:
        return session
    if previous.session_id != session:
        raise ResumeEvidenceError(
            "completed turn has a different session from the forward boundary"
        )
    _verify_completed(previous, entry, config, home=home, connection=connection)
    return None


def _match_hint(entry: AgentConfig, session: str | None) -> None:
    if entry.initial_session_id is not None and entry.initial_session_id != session:
        raise ResumeEvidenceError(
            "configured initial session conflicts with durable provider evidence"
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


def _verify_imported(
    conn: Connection, selected: UUID, entry: AgentConfig, config: NodeConfig, *, home: Path
) -> str:
    scope = read_record_binding_range(conn, selected)
    if scope is None or scope.harness != entry.harness.value or scope.sealed_end <= scope.floor:
        raise ResumeEvidenceError("selected provider binding cannot prove the configured harness")
    if str(UUID(scope.session_id)) != scope.session_id:
        raise ResumeEvidenceError("selected provider session is not canonical")
    _match_hint(entry, scope.session_id)
    workspace, provider = _record_paths(entry, config, home=home)
    require_end = scope.harness != "claude_code"
    if require_end and scope.floor != 0:
        raise ResumeEvidenceError("provider import must seal the whole record from byte zero")
    match scope.harness:
        case "codex":
            record = unique_resume_rollout(provider, scope.session_id, allow_compressed=True)
        case "antigravity":
            record = agy_owner_record_path(provider, scope.session_id)
        case "claude_code":
            record = project_record_path(provider, workspace, scope.session_id)
    locators = chain.from_iterable(
        part.locators for part in iter_record_binding_batches(conn, selected)
    )
    load_sent = archived_sent_loader(
        conn, agent_id=scope.agent_id, epoch=scope.epoch, harness=scope.harness
    )
    for _ in staged_record_binding_batches(
        record, scope, locators, require_record_end=require_end, load_sent=load_sent
    ):
        pass
    return scope.session_id
