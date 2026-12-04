# meiva:link base/lm/harness/docs/fork.md

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import TypeGuard
from uuid import UUID

from claude_agent_sdk import (
    SessionKey,
    SessionListSubkeysKey,
    SessionStore,
    SessionStoreEntry,
    SessionStoreListEntry,
    SessionSummaryEntry,
    fork_session_via_store,
    project_key_for_directory,
)
from claude_agent_sdk import (
    __version__ as sdk_version,
)

from base.host.atomic_io import write_bytes_atomic
from base.host.boundary.json_values import is_object_list
from base.lm.harness.claude.reconciliation.transcript import claude_home
from base.lm.harness.registry import SessionRecord
from base.lm.harness.session.evidence.fork import (
    CloneEvidence,
    CloneJournal,
    CloneUnknownError,
    ContextCut,
    EffectFloor,
    bounded_record,
    digest,
    object_rows,
    source_probe_rows,
)

# meiva:link base/lm/harness/docs/fork.md
_TRANSCRIPT_TYPES = frozenset({"user", "assistant", "attachment", "system", "progress"})
_REWRITTEN = frozenset(
    {
        "uuid",
        "parentUuid",
        "logicalParentUuid",
        "sessionId",
        "timestamp",
        "isSidechain",
        "forkedFrom",
        "teamName",
        "agentName",
        "slug",
        "sourceToolAssistantUUID",
    }
)


def _encode(rows: list[SessionStoreEntry]) -> bytes:
    return b"".join((json.dumps(row, ensure_ascii=False) + "\n").encode() for row in rows)


def _store_entry(row: dict[str, object]) -> TypeGuard[SessionStoreEntry]:
    return isinstance(row.get("type"), str) and all(
        key not in row or isinstance(row[key], str) for key in ("uuid", "timestamp")
    )


class _StagingStore(SessionStore):
    def __init__(self, directory: Path, source: str) -> None:
        self.directory = directory
        self.source = source

    async def load(self, key: SessionKey) -> list[SessionStoreEntry] | None:
        if key["session_id"] != self.source:
            return None
        data = await asyncio.to_thread(bounded_record, self.directory / "source.jsonl")
        rows = await asyncio.to_thread(object_rows, data)
        return [row for row in rows if _store_entry(row)]

    async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
        if key["session_id"] == self.source:
            raise CloneUnknownError("clone_unknown: SDK tried to write to its fork source")
        await asyncio.to_thread(
            write_bytes_atomic, self.directory / "clone.jsonl", _encode(entries), sync_parent=True
        )

    async def list_sessions(self, project_key: str) -> list[SessionStoreListEntry]:
        raise NotImplementedError

    async def list_session_summaries(self, project_key: str) -> list[SessionSummaryEntry]:
        raise NotImplementedError

    async def delete(self, key: SessionKey) -> None:
        raise NotImplementedError

    async def list_subkeys(self, key: SessionListSubkeysKey) -> list[str]:
        raise NotImplementedError


def _text_id(value: object) -> str:
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise CloneUnknownError("clone_unknown: invalid Claude session or message UUID")
    return value


def _payload(row: dict[str, object]) -> dict[str, object]:
    return {key: value for key, value in row.items() if key not in _REWRITTEN}


def _parent(row: dict[str, object], by_id: dict[str, dict[str, object]]) -> str | None:
    parent = row.get("parentUuid")
    seen: set[str] = set()
    while isinstance(parent, str) and parent in by_id and parent not in seen:
        if by_id[parent]["type"] != "progress":
            return parent
        seen.add(parent)
        parent = by_id[parent].get("parentUuid")
    return None


def _replacement_rows(rows: list[dict[str, object]], session: str) -> list[object]:
    result: list[object] = []
    for row in rows:
        entries = row.get("replacements")
        if (
            row.get("type") == "content-replacement"
            and row.get("sessionId") == session
            and is_object_list(entries)
        ):
            result.extend(entries)
    return result


def _main_transcript(rows: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    return {
        str(row["uuid"]): row
        for row in rows
        if row.get("type") in _TRANSCRIPT_TYPES
        and isinstance(row.get("uuid"), str)
        and not row.get("isSidechain")
    }


def _child_ids(
    original: list[dict[str, object]], copied: list[dict[str, object]], child: str
) -> list[str]:
    identities = [_text_id(row.get("uuid")) for row in copied]
    parent_ids = {row.get("uuid") for row in original if isinstance(row.get("uuid"), str)}
    if len(set(identities)) != len(copied) or parent_ids.intersection(identities):
        raise CloneUnknownError("clone_unknown: Claude reused a source identity")
    if any(row.get("sessionId") != child for row in copied):
        raise CloneUnknownError("clone_unknown: Claude row has a different child session")
    return identities


def _verify_message(
    row: dict[str, object],
    copied: dict[str, object],
    *,
    source: str,
    transcript: dict[str, dict[str, object]],
    mapping: dict[str, str],
) -> None:
    logical = row.get("logicalParentUuid")
    parent = _parent(row, transcript)
    if (
        copied.get("forkedFrom") != {"sessionId": source, "messageUuid": row["uuid"]}
        or copied.get("parentUuid") != (mapping.get(parent) if parent is not None else None)
        or copied.get("logicalParentUuid")
        != (mapping.get(logical) if isinstance(logical, str) else logical)
        or copied.get("isSidechain") is not False
        or _payload(copied) != _payload(row)
    ):
        raise CloneUnknownError("clone_unknown: Claude inheritance does not match the source")


def _verify_auxiliary(
    original: list[dict[str, object]],
    auxiliary: list[dict[str, object]],
    *,
    source: str,
    child: str,
) -> None:
    replacements = _replacement_rows(original, source)
    expected = (["content-replacement"] if replacements else []) + ["custom-title"]
    if [row.get("type") for row in auxiliary] != expected or replacements != _replacement_rows(
        auxiliary, child
    ):
        raise CloneUnknownError("clone_unknown: Claude auxiliary records do not match the source")


def _inheritance(
    original: list[dict[str, object]], copied: list[dict[str, object]], *, source: str, child: str
) -> tuple[tuple[str, str], ...]:
    transcript = _main_transcript(original)
    source_ids = [key for key, row in transcript.items() if row["type"] != "progress"]
    size = len(source_ids)
    if not size or len(copied) < size:
        raise CloneUnknownError("clone_unknown: Claude fork is missing inherited rows")
    identities = _child_ids(original, copied, child)
    mapping = dict(zip(source_ids, identities[:size], strict=True))
    for source_id, message in zip(source_ids, copied[:size], strict=True):
        _verify_message(
            transcript[source_id], message, source=source, transcript=transcript, mapping=mapping
        )
    _verify_auxiliary(original, copied[size:], source=source, child=child)
    return tuple(mapping.items())


def _install(journal: CloneJournal, home: Path, origin: SessionRecord) -> CloneEvidence:
    original = bounded_record(journal.directory / "source.jsonl")
    copied = bounded_record(journal.directory / "clone.jsonl")
    parent_rows, child_rows = object_rows(original), object_rows(copied)
    child = _text_id(child_rows[0].get("sessionId") if child_rows else None)
    if child == origin.session_id or not copied.endswith(b"\n"):
        raise CloneUnknownError("clone_unknown: incomplete Claude clone")
    inherited = _inheritance(parent_rows, child_rows, source=origin.session_id, child=child)
    project = project_key_for_directory(journal.intent.cwd)
    destination = home / "projects" / project / f"{child}.jsonl"
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if destination.exists():
        with destination.open("rb") as stream:
            if stream.read(len(copied)) != copied:
                raise CloneUnknownError("clone_unknown: existing child transcript differs")
    else:
        write_bytes_atomic(destination, copied, sync_parent=True)
    return CloneEvidence(
        context=ContextCut(
            source_session_id=origin.session_id,
            child_session_id=child,
            provider_version=f"claude-agent-sdk/{sdk_version}",
            history_digest=digest(original),
            inherited_ids=inherited,
        ),
        effect_floor=EffectFloor(
            source=str(destination), end=len(copied), anchor_digest=digest(copied)
        ),
    )


def _source_transcript(home: Path, origin: SessionRecord) -> Path | None:
    _ = _text_id(origin.session_id)
    projects = home / "projects"
    name = f"{origin.session_id}.jsonl"
    path = projects / project_key_for_directory(origin.cwd) / name
    if path.is_file():
        return path
    matches = projects.glob(f"*/{name}")
    candidate = next(matches, None)
    return candidate if next(matches, None) is None else None


def fork_source_available(environ: Mapping[str, str], origin: SessionRecord) -> bool:
    transcript = _source_transcript(claude_home(None, environ), origin)
    if transcript is None:
        return False
    return any(
        row.get("sessionId") == origin.session_id
        and row.get("type") in _TRANSCRIPT_TYPES
        and row.get("type") != "progress"
        and isinstance(row.get("uuid"), str)
        for row in source_probe_rows(transcript)
    )


def _stage_source(journal: CloneJournal, home: Path, origin: SessionRecord) -> None:
    path = _source_transcript(home, origin)
    if path is None:
        raise CloneUnknownError("clone_unknown: Claude source transcript is missing or ambiguous")
    data = bounded_record(path)
    prefix = data[: data.rfind(b"\n") + 1]
    write_bytes_atomic(journal.directory / "source.jsonl", prefix, sync_parent=True)


async def clone_claude(
    journal: CloneJournal,
    home: Path,
    origin: SessionRecord,
    *,
    on_created: Callable[[str], Awaitable[None]] | None = None,
) -> CloneEvidence:
    reserved = await asyncio.to_thread(journal.reserve)
    sealed = await asyncio.to_thread(journal.recover)
    if sealed is not None:
        return sealed
    if reserved:
        await asyncio.to_thread(_stage_source, journal, home, origin)
        _ = await fork_session_via_store(
            _StagingStore(journal.directory, origin.session_id),
            origin.session_id,
            directory=origin.cwd,
        )
    if not (journal.directory / "clone.jsonl").is_file():
        raise CloneUnknownError("clone_unknown: no unique staged Claude clone")
    evidence = await asyncio.to_thread(_install, journal, home, origin)
    if reserved and on_created is not None:
        await on_created(evidence.context.child_session_id)
    await asyncio.to_thread(journal.seal, evidence)
    for name in ("source.jsonl", "clone.jsonl"):
        (journal.directory / name).unlink(missing_ok=True)
    return evidence
