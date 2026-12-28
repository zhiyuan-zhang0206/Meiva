"""Everything of one Agent that a move carries, read from this Host's files."""

import json
import shutil
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.host.boundary.untyped import object_of
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.registry import FileSessionRegistry
from base.paths import harness_root, harness_sessions_dir
from meiva_meta_harness.agent_host.transfer.manifest import Destination, Root
from meiva_meta_harness.agent_host.transfer.pack import PackItem
from meiva_meta_harness.agent_host.transfer.snapshot import snapshot
from meiva_meta_harness.domain.inbox import sqlite_store
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    Insert,
    OperationKey,
    OriginPrincipal,
    decide_inbound,
)
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_AGENT_DB = "agent.db"
_PAIRS = TypeAdapter(list[tuple[str | None, str | None]])


class _SessionMeta(BaseModel):
    cwd: str | None = None


class _Row(BaseModel):
    payload: _SessionMeta


_FIRST_ROW = TypeAdapter(_Row)

type Roots = Mapping[Root, Path]


def transfers_dir(roots: Roots) -> Path:
    """What this Host is sending, and the records of what it received."""
    return roots[Root.HOST_HOME] / "state" / "transfer"


def _agent_dir(roots: Roots, agent: UUID) -> Path:
    return roots[Root.HOST_HOME] / "state" / "agents" / str(agent)


def _harness_dir(roots: Roots, agent: UUID) -> Path:
    return harness_root(roots[Root.MEIVA_HOME]) / "state" / "agents" / str(agent)


def _bindings(roots: Roots) -> FileSessionRegistry:
    return FileSessionRegistry(harness_sessions_dir(home=roots[Root.HOST_HOME] / "state"))


def _claude_dir(claude_home: Path, workspace: Path) -> Path:
    return project_record_path(claude_home, workspace, "_").parent


def used_sessions(roots: Roots, agent: UUID, *, timeout_s: float) -> frozenset[tuple[str, str]]:
    """The (harness, session) pairs this Agent has bound or has a turn of."""
    bound = {(record.harness, record.session_id) for record in _bindings(roots).records(agent.int)}
    database = _agent_dir(roots, agent) / _AGENT_DB
    with AGENT_DB.read(database, timeout_s=timeout_s) as conn:
        cursor = conn.execute(
            "SELECT DISTINCT json_extract(result_json, '$.harness'), "
            "json_extract(result_json, '$.session_id') FROM host_projected_turns"
        )
        turns = _PAIRS.validate_python(object_of(cursor.fetchall), strict=True)
    return frozenset(bound) | {(h, s) for h, s in turns if h is not None and s is not None}


def _codex_rollouts(codex_home: Path, workspace: Path, sessions: set[str]) -> list[Path]:
    """Every rollout of the sessions named, or started in the workspace."""
    found: set[Path] = set()
    for root in (codex_home / "sessions", codex_home / "archived_sessions"):
        for path in root.rglob("rollout-*"):
            if any(session in path.name for session in sessions) or _started_in(path, workspace):
                found.add(path)
    return sorted(found)


def _started_in(rollout: Path, workspace: Path) -> bool:
    if rollout.suffix != ".jsonl" or not rollout.is_file():
        return False
    with rollout.open("rb") as handle:
        first = handle.readline()
    try:
        row = _FIRST_ROW.validate_json(first)
    except ValueError:
        return False
    return row.payload.cwd == str(workspace)


def originals(
    roots: Roots, agent: UUID, workspace: Path, sessions: frozenset[tuple[str, str]]
) -> list[tuple[Root, Path]]:
    """Each file or directory of the Agent that exists here, its own database last."""
    bindings = _bindings(roots)
    codex = {session for harness, session in sessions if harness == Harness.CODEX.value}
    paths = [
        *((Root.CODEX_HOME, p) for p in _codex_rollouts(roots[Root.CODEX_HOME], workspace, codex)),
        (Root.CLAUDE_HOME, _claude_dir(roots[Root.CLAUDE_HOME], workspace)),
        *(
            (Root.HOST_HOME, bindings.path(agent.int, record.harness))
            for record in bindings.records(agent.int)
        ),
        (Root.MEIVA_HOME, workspace),
        (Root.MEIVA_HOME, _harness_dir(roots, agent)),
        (Root.HOST_HOME, _agent_dir(roots, agent)),
    ]
    return [(root, path) for root, path in paths if path.exists()]


def _add_notice(
    database: Path, agent: UUID, transfer_id: str, notice: str, *, darwin: bool, timeout_s: float
) -> None:
    request = InboundRequest(
        agent=agent,
        principal=OriginPrincipal("system"),
        operation_key=OperationKey(f"host-move:{transfer_id}"),
        kind=InboxKind.SYSTEM_NOTICE,
        content=notice,
    )
    with AGENT_DB.write(database, darwin=darwin, timeout_s=timeout_s) as conn:
        # A pid names a process of this machine only.
        _ = conn.execute("DELETE FROM host_harness_process")
        receipt = sqlite_store.read_receipt(conn, agent, request.principal, request.operation_key)
        decision = decide_inbound(receipt, request)
        if isinstance(decision, Insert):
            _ = sqlite_store.insert_inbound(conn, request, digest=decision.digest)


def pack_items(
    roots: Roots,
    agent: UUID,
    workspace: Path,
    sessions: frozenset[tuple[str, str]],
    *,
    target_roots: Roots,
    target_workspace: Path,
    staging: Path,
    transfer_id: str,
    notice: str,
    darwin: bool,
    timeout_s: float,
) -> list[PackItem]:
    """What to send and where it goes there. Databases and session bindings are copied into
    `staging` first: the copy of the Agent's database gets `notice`, the originals stay."""
    staging.mkdir(mode=0o700, parents=True)
    items: list[PackItem] = []
    for root, path in originals(roots, agent, workspace, sessions):
        source, relative = path, path.relative_to(roots[root])
        if path == workspace:
            relative = target_workspace.relative_to(target_roots[root])
        elif root is Root.CLAUDE_HOME:
            moved = _claude_dir(target_roots[root], target_workspace)
            relative = moved.relative_to(target_roots[root])
        elif path in (_agent_dir(roots, agent), _harness_dir(roots, agent)):
            source = staging / ("agent" if root is Root.HOST_HOME else "harness")
            snapshot(path, source)
            if root is Root.HOST_HOME:
                _add_notice(
                    source / _AGENT_DB,
                    agent,
                    transfer_id,
                    notice,
                    darwin=darwin,
                    timeout_s=timeout_s,
                )
        elif root is Root.HOST_HOME:
            source = staging / path.name
            _ = shutil.copy2(path, source)
            record = TypeAdapter(dict[str, object]).validate_json(path.read_bytes())
            _ = source.write_text(json.dumps({**record, "cwd": str(target_workspace)}))
        items.append(PackItem(source, Destination(root=root, path=relative.as_posix())))
    return items


def archive(
    roots: Roots,
    agent: UUID,
    workspace: Path,
    sessions: frozenset[tuple[str, str]],
    into: Path,
) -> None:
    """Move the originals out of the way, never deleting. Running it again finishes the job."""
    for root, path in originals(roots, agent, workspace, sessions):
        kept = into / root.value / path.relative_to(roots[root])
        name, number = kept.name, 0
        while kept.exists():
            number += 1
            kept = kept.with_name(f"{name}.{number}")
        kept.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _ = shutil.move(path, kept)
