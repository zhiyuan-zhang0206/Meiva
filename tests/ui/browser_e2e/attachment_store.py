"""Uploads kept by the host's own code, in an Agent database of its own for each Agent."""

from __future__ import annotations

import shutil
import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from pydantic import JsonValue

from meiva_meta_harness.domain.upload_delivery.host_attachments import (
    AttachmentChunk,
    AttachmentPart,
    AttachmentRequest,
    AttachmentStaged,
    AttachmentWindow,
    attachment_info,
    claim_chat_attachments,
    discard_attachment,
    read_attachment,
    stage_attachment,
    stored_file,
)
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_TIMEOUT_S = 5.0
_DARWIN = sys.platform == "darwin"


@dataclass(slots=True)
class AttachmentStore:
    root: Path
    fail_uploads: bool = False
    uploads_held: bool = False
    """While set, no part of a file is taken: an upload lasts until the test ends it."""
    discarded: list[str] = field(default_factory=list)

    def reset(self) -> None:
        self.fail_uploads = False
        self.uploads_held = False
        self.discarded.clear()
        shutil.rmtree(self.root, ignore_errors=True)

    @contextmanager
    def _database(self, agent_id: str) -> Generator[Connection]:
        self.root.mkdir(exist_ok=True)
        path = self.root / f"{agent_id}.sqlite3"
        AGENT_DB.ensure(path, darwin=_DARWIN, timeout_s=_TIMEOUT_S)
        with AGENT_DB.write(path, darwin=_DARWIN, timeout_s=_TIMEOUT_S) as conn:
            yield conn

    def stage(self, agent_id: str, key: UUID, chunk: AttachmentChunk) -> AttachmentStaged:
        part = AttachmentPart(
            agent=UUID(agent_id),
            id=key,
            mode="stage",
            name=chunk.name,
            sha256=chunk.sha256,
            size=chunk.size,
            offset=chunk.offset,
            data=chunk.data,
        )
        with self._database(agent_id) as conn:
            return AttachmentStaged(received=stage_attachment(conn, part))

    def read(self, agent_id: str, key: UUID, offset: int) -> AttachmentWindow:
        request = AttachmentRequest(agent=UUID(agent_id), id=key, mode="read", offset=offset)
        with self._database(agent_id) as conn:
            return read_attachment(conn, request)

    def discard(self, agent_id: str, key: UUID) -> None:
        self.discarded.append(str(key))
        with self._database(agent_id) as conn:
            discard_attachment(conn, key)

    def claim(self, agent_id: str, keys: list[UUID]) -> list[JsonValue]:
        """Keep the files for a message and describe them as its row does."""
        with self._database(agent_id) as conn:
            files = [stored_file(conn, key) for key in keys]
            claim_chat_attachments(conn, files)
        return [attachment_info(file).model_dump(mode="json") for file in files]
