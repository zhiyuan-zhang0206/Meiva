import asyncio
import errno
import logging
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Literal
from uuid import UUID

from base.agents.to_user.models import WorkspaceDocumentResponse
from mmhr.agent_host.invocation.host_local import HostLocalWrites
from mmhr.agent_host.invocation.host_runtime.user_views.user_attachments import (
    AttachedReceipt,
    AttachmentSend,
    QuoteUnavailableError,
    UserAttachments,
)
from mmhr.browser_http.contracts.receipts import AttachedSendReceipt
from mmhr.browser_http.contracts.session import BrowserError
from mmhr.domain.inbox.host_write import OriginPrincipal
from mmhr.domain.to_user.document import read_workspace_document, workspace_document_path
from mmhr.domain.to_user.file_hold import FileHold
from mmhr.domain.to_user.file_stream import FileStream, file_stream, fixed_stream
from mmhr.domain.to_user.file_watch import WatchedDocument, WatchTarget, watch_files
from mmhr.domain.to_user.host_links import LinkedFilePolicy
from mmhr.domain.to_user.host_workspace import (
    HostFileMediaRead,
    HostWorkspaceRead,
    WorkspaceDirectoryError,
    WorkspaceFileChangedError,
    open_host_file,
    read_host_workspace,
    watched_path,
)
from mmhr.domain.upload_delivery.host_attachments import AttachmentUnavailableError

from ..capabilities.user.contracts import (
    JSONAnswer,
    UserWorkspaceDocument,
    user_json,
    user_receipt,
)
from .auto_label.service import AutoLabelService
from .quote_admission import valid_host_quote

_DOCUMENT_BYTES = 1 << 20


def file_error(status: int, code: str) -> JSONAnswer:
    return user_json(status, BrowserError(code=code).wire())


def _file_failure(error: Exception) -> JSONAnswer:
    if isinstance(error, WorkspaceFileChangedError):
        return user_json(409, BrowserError(code="file_changed").wire())
    if isinstance(error, WorkspaceDirectoryError):
        return user_json(400, BrowserError(code="file_is_directory").wire())
    if isinstance(error, (FileNotFoundError, NotADirectoryError, LookupError)):
        return user_json(404, BrowserError(code="file_not_found").wire())
    if isinstance(error, PermissionError):
        return user_json(403, BrowserError(code="file_unreadable").wire())
    if isinstance(error, ValueError) or (isinstance(error, OSError) and error.errno == errno.ELOOP):
        return user_json(400, BrowserError(code="file_invalid_request").wire())
    _log.warning("Host file read failed: %s: %s", type(error).__name__, error)
    return file_error(500, "file_host_failed")


_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class UserFiles:
    writes: HostLocalWrites
    principal: OriginPrincipal
    agent: UUID
    workspace: Path | None
    policy: LinkedFilePolicy | None = None
    alias: int | None = None
    on_attachment_committed: Callable[[], None] | None = None
    auto_label: AutoLabelService | None = None

    async def respond(
        self, action: Literal["workspace_document", "workspace_files", "attachment"], raw: bytes
    ) -> JSONAnswer:
        if action == "workspace_document":
            return await asyncio.to_thread(self._read_document, raw)
        if action == "workspace_files":
            return await self._workspace(raw)
        return await self._attachment(raw)

    def _read_document(self, raw: bytes) -> JSONAnswer:
        query = UserWorkspaceDocument.model_validate_json(raw)
        self._require_agent(query.agent)
        workspace = self.workspace
        if workspace is None:
            return user_json(503, BrowserError(error="workspace document is unavailable").wire())
        try:
            with self.writes.local_turn_transaction(self.agent, write=False):
                content, modified = read_workspace_document(
                    workspace, query.kind, max_bytes=_DOCUMENT_BYTES
                )
        except (OSError, ValueError):
            return user_json(503, BrowserError(error="workspace document is unavailable").wire())
        return user_json(
            200,
            WorkspaceDocumentResponse(content=content, modified_at=modified).model_dump(
                mode="json"
            ),
        )

    async def _workspace(self, raw: bytes) -> JSONAnswer:
        query = HostWorkspaceRead.model_validate_json(raw)
        self._require_agent(query.agent)
        workspace = self.workspace
        if workspace is None:
            return file_error(404, "agent_not_found")
        return await asyncio.to_thread(self._read_workspace, workspace, query)

    def _read_workspace(self, workspace: Path, query: HostWorkspaceRead) -> JSONAnswer:
        # The transaction holds a lock every Agent of this Host shares, so it covers the custody
        # check only: a slow disk must not stop the others.
        with self.writes.local_turn_transaction(self.agent, write=False):
            pass
        try:
            result = read_host_workspace(workspace, query, policy=self.policy)
        except (OSError, ValueError) as error:
            return _file_failure(error)
        return 200, result.model_dump_json().encode(), "application/json"

    async def _attachment(self, raw: bytes) -> JSONAnswer:
        context = UserAttachments(self.writes, self.principal, self.agent, self.workspace)
        check_quote = partial(valid_host_quote, self.writes, self.principal, self.agent)
        try:
            result = await context.apply(raw, check_quote=check_quote)
        except QuoteUnavailableError:
            return user_json(
                409,
                BrowserError(
                    code="quote_unavailable", error="The quoted message is unavailable"
                ).wire(),
            )
        except AttachmentUnavailableError as error:
            unavailable = ", ".join(
                f"{item.file_id}:missing"
                if item.reason == "missing"
                else f"{item.file_id}:incomplete({item.received}/{item.size})"
                for item in error.items
            )
            _log.warning("Attachment unavailable: agent=%s unavailable=%s", self.agent, unavailable)
            return user_json(
                404,
                BrowserError(
                    code="attachment_unavailable", error="attachment is unavailable"
                ).wire(),
            )
        except OSError as error:
            return _file_failure(error)
        if isinstance(result, AttachedReceipt):
            if result.result.inserted:
                if self.on_attachment_committed is not None:
                    self.on_attachment_committed()
                if self.auto_label is not None:
                    content = AttachmentSend.model_validate_json(raw).content
                    prompt = await asyncio.to_thread(
                        self.auto_label.check_prompt, self.agent, content
                    )
                    if prompt is not None:
                        _ = self.auto_label.schedule(self.agent, prompt)
            receipt = user_receipt(result.result.receipt)
            return user_json(
                200,
                AttachedSendReceipt(
                    agent=receipt.agent,
                    operation_key=receipt.operation_key,
                    digest=receipt.digest,
                    inbox_id=receipt.inbox_id,
                    inbox_operation_id=receipt.inbox_operation_id,
                    inserted=result.result.inserted,
                    attachment_payload=result.payload,
                ).model_dump(mode="json"),
            )
        return 200, result.model_dump_json().encode(), "application/json"

    def _require_agent(self, agent: UUID) -> None:
        if agent != self.agent:
            raise ValueError("user file request targets a different Agent")


@dataclass(frozen=True, slots=True)
class LocalFileStreams:
    """Opens a file of an Agent this Host runs, for the browser to read in pieces.

    Raises `NotCurrentHostError` when the Agent has left this Host.
    """

    writes: HostLocalWrites
    workspaces: Mapping[UUID, Path]
    policy: LinkedFilePolicy | None = None

    @asynccontextmanager
    async def open(self, request: HostFileMediaRead) -> AsyncGenerator[FileStream]:
        with FileHold() as file:
            yield await asyncio.to_thread(self._open, request, file)

    def _open(self, request: HostFileMediaRead, file: FileHold) -> FileStream:
        workspace = self.workspaces.get(request.agent)
        if workspace is None:
            return fixed_stream(*file_error(404, "agent_not_found"))
        try:
            with self.writes.local_turn_transaction(request.agent, write=False):
                pass
            opened = open_host_file(workspace, request, file, policy=self.policy)
        except (OSError, ValueError) as error:
            return fixed_stream(*_file_failure(error))
        return file_stream(opened, request)


@dataclass(frozen=True, slots=True)
class LocalFileWatch:
    """Hears changes of the files a page shows of an Agent this Host runs. A failure only ends
    those reports, with a warning: the files are still read on request."""

    workspaces: Mapping[UUID, Path]
    policy: LinkedFilePolicy | None = None

    async def follow(
        self,
        agent: UUID,
        targets: Sequence[WatchTarget],
        changed: Callable[[int], None],
        stop: asyncio.Event,
    ) -> None:
        try:
            paths = await asyncio.to_thread(self._paths, agent, targets)
            await watch_files(paths, changed, stop)
        except Exception as error:
            # Nobody awaits this before the page's stream closes, where it must not surface.
            _log.warning("Cannot watch open files: %s: %s", type(error).__name__, error)

    def _paths(self, agent: UUID, targets: Sequence[WatchTarget]) -> list[Path | None]:
        """What reading each target would open; None for one that cannot be read."""
        workspace = self.workspaces.get(agent)
        if workspace is None:
            return []
        return [
            workspace_document_path(workspace, target.document, max_bytes=_DOCUMENT_BYTES)
            if isinstance(target, WatchedDocument)
            else watched_path(workspace, target, policy=self.policy)
            for target in targets
        ]
