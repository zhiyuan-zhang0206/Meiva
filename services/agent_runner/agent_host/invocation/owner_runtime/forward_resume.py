import os
from collections.abc import Generator
from contextlib import contextmanager
from hashlib import file_digest, sha256
from io import BufferedReader
from pathlib import Path
from sqlite3 import Connection
from stat import S_IMODE, S_ISREG

import zstandard

from base.agents.runtime_events.provider_binding import (
    RecordBindingRange,
    staged_record_binding_batches,
)
from base.cluster.authority.peer_contract.ed25519 import verify_ed25519
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.lm.harness.antigravity.timing_store import timing_path
from base.lm.harness.antigravity.transcript.input_store import input_locations_path, inputs_path
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.codex.transcript.window import unique_resume_rollout
from base.lm.harness.registry import FileSessionRegistry
from base.lm.harness.session.evidence.record import file_signature, json_object
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES
from services.agent_runner.agent_host.invocation.provider.agy_record import agy_owner_record_path

from .config import AgentConfig, NodeConfig, require_external_directory
from .forward_resume_proof import ForwardCompanions, ForwardResumeProof


def verify_forward_resume(
    conn: Connection,
    signed: tuple[ForwardResumeProof, bytes],
    entry: AgentConfig,
    config: NodeConfig,
    *,
    home: Path,
    previously_completed: bool,
) -> str:
    proof, signature = signed
    if entry.forward_resume_registry is None:
        raise ValueError("staged forward resume needs an explicit private registry root")
    _verify_custody(conn, proof, signature, entry, config)
    workspace = require_external_directory(entry.workspace, home=home)
    registry_root = require_external_directory(entry.forward_resume_registry, home=home)
    _, provider_home = config.provider_for(entry)
    provider = require_external_directory(provider_home, home=home)
    session = str(proof.session_id)
    uid = home.stat().st_uid
    _verify_registry(registry_root, workspace, proof, session, uid)
    record = _record_path(provider, workspace, proof, session)
    scope = RecordBindingRange(
        wire_version=1,
        agent_id=proof.legacy_agent_id,
        epoch=proof.legacy_epoch,
        harness=proof.harness,
        session_id=session,
        binding_id=proof.operation,
        binding_revision=0,
        placement_revision=proof.legacy_placement_revision,
        record_revision="forward-prefix-validation-only",
        floor=0,
        sealed_end=proof.forward_floor,
        start_anchor="0" * 64,
        seal_anchor=proof.prefix_anchor,
    )
    if not previously_completed:
        if _digest(record, uid=uid) != proof.record_sha256:
            raise ValueError("the initial provider record differs from the fenced forward capture")
        if proof.companions is not None:
            _verify_companions(record, proof.companions, uid)
    if proof.harness == "codex":
        _verify_codex_header(record, session, uid)
    for _ in staged_record_binding_batches(
        record, scope, (), require_record_end=not previously_completed
    ):
        pass
    return session


def _verify_custody(
    conn: Connection,
    proof: ForwardResumeProof,
    signature: bytes,
    entry: AgentConfig,
    config: NodeConfig,
) -> None:
    operator = bytes.fromhex(config.operator_key)
    if not verify_ed25519(operator, proof.signing_bytes(), signature):
        raise ValueError("forward resume operator signature does not verify")
    origin = entry.chain()[0]
    if (
        (proof.agent, proof.cluster, proof.harness)
        != (entry.agent, config.cluster, entry.harness.value)
        or origin.kind is not LinkKind.ORIGIN
        or (proof.original_owner, proof.origin_digest) != (origin.owner_node, origin.digest())
    ):
        raise ValueError("forward resume proof belongs to another Agent, harness or original owner")
    store = AgentAuthorityStore(config.cluster, entry.agent, config.node)
    current = store.read(conn)
    if (
        current.placement.digests[:1] != (proof.origin_digest,)
        or current.placement.owner_node != config.node
    ):
        raise ValueError(
            "forward resume requires committed local placement from the reviewed origin"
        )
    if conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'legacy_offline_scope'"
    ).fetchone() is None or conn.execute("SELECT scope FROM legacy_offline_scope").fetchall() != [
        (proof.source_stage_scope_sha256,)
    ]:
        raise ValueError("forward resume proof does not match the Agent's frozen staging scope")


def _verify_registry(
    root: Path, workspace: Path, proof: ForwardResumeProof, session: str, uid: int
) -> None:
    if sha256(str(workspace).encode()).hexdigest() != proof.workspace_path_sha256:
        raise ValueError("forward resume workspace is different from the captured workspace")
    registry = FileSessionRegistry(root)
    path = registry.path(proof.legacy_agent_id, proof.harness)
    if _digest(path, uid=uid, private=True) != proof.source_registry_sha256:
        raise ValueError("forward resume registry is different from the frozen source")
    record = registry.load(proof.legacy_agent_id, harness=proof.harness)
    if record is None or _digest(path, uid=uid, private=True) != proof.source_registry_sha256:
        raise ValueError("forward resume registry is missing or changed during verification")
    if (record.agent_id, record.harness, record.session_id, record.cwd, record.generation) != (
        proof.legacy_agent_id,
        proof.harness,
        session,
        str(workspace),
        proof.provider_generation,
    ):
        raise ValueError("forward resume registry disagrees on legacy Agent, session or generation")


def _record_path(provider: Path, workspace: Path, proof: ForwardResumeProof, session: str) -> Path:
    match proof.harness:
        case "codex":
            return unique_resume_rollout(provider, session, allow_compressed=True)
        case "claude_code":
            return project_record_path(provider, workspace, session)
        case "antigravity":
            return agy_owner_record_path(provider, session)


def _verify_companions(record: Path, proof: ForwardCompanions, uid: int) -> None:
    ledger = inputs_path(record)
    for path, expected in (
        (ledger, proof.input_ledger),
        (input_locations_path(ledger), proof.unproven_inputs),
        (timing_path(record), proof.timing),
    ):
        try:
            observed = _digest(path, uid=uid)
        except FileNotFoundError:
            observed = None
        if observed != expected:
            raise ValueError("Antigravity companion files differ from the frozen forward capture")


def _verify_codex_header(record: Path, session: str, uid: int) -> None:
    with _file(record, uid=uid) as source:
        if record.name.endswith(".jsonl.zst"):
            with BufferedReader(
                zstandard.ZstdDecompressor(max_window_size=MAX_BLOCK_BYTES).stream_reader(source)
            ) as scanner:
                header = scanner.readline(MAX_BLOCK_BYTES + 1)
        else:
            header = source.readline(MAX_BLOCK_BYTES + 1)
    if len(header) > MAX_BLOCK_BYTES or not header.endswith(b"\n"):
        raise ValueError("Codex forward resume lacks a complete native session header")
    row = json_object(header)
    match row:
        case {"type": "session_meta", "payload": {"id": str() as held}} if held == session:
            return
        case _:
            raise ValueError("Codex forward resume has a different native session header")


def _digest(path: Path, *, uid: int, private: bool = False) -> str:
    with _file(path, uid=uid, private=private) as source:
        opened = os.fstat(source.fileno())
        digest = file_digest(source, "sha256").hexdigest()
        if file_signature(opened) != file_signature(os.fstat(source.fileno())):
            raise ValueError("a frozen forward resume file changed while reading")
        return digest


@contextmanager
def _file(path: Path, *, uid: int, private: bool = False) -> Generator[BufferedReader]:
    if path != path.resolve(strict=True):
        raise ValueError("forward resume evidence must name a direct local file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != uid:
            raise ValueError("forward resume evidence must be an owner-held regular file")
        if private and S_IMODE(info.st_mode) != 0o600:
            raise ValueError("forward resume registry must be private")
        yield stream
