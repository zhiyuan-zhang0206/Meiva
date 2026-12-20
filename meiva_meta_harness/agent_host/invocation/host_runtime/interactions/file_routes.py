import asyncio
import errno
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Literal
from uuid import UUID

from base.agents.to_user.models import WorkspaceDocumentResponse, WorkspaceFileResponse
from meiva.support.to_user.document import read_workspace_document
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites, HostScopeCheck
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_attachments import (
    AttachedReceipt,
    QuoteUnavailableError,
    UserAttachments,
)
from meiva_meta_harness.browser_http.contracts.receipts import AttachedSendReceipt
from meiva_meta_harness.browser_http.contracts.session import BrowserError
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError, OriginPrincipal
from meiva_meta_harness.domain.to_user.host_links import LinkedFilePolicy, verify_link_target
from meiva_meta_harness.domain.to_user.host_workspace import (
    HostWorkspaceRead,
    WorkspaceDirectoryError,
    WorkspaceFileChangedError,
    read_host_linked_file,
    read_host_workspace,
)

from ..capabilities.user.contracts import (
    JSONAnswer,
    UserWorkspaceDocument,
    user_json,
    user_receipt,
)
from .linked_reply import LinkedReply, ReplyReader
from .quote_admission import valid_host_quote


def _file_failure(error: Exception) -> JSONAnswer:
    if isinstance(error, WorkspaceFileChangedError):
        return user_json(409, BrowserError(code="file_changed").wire())
    if isinstance(error, WorkspaceDirectoryError):
        return user_json(400, BrowserError(code="file_is_directory").wire())
    if isinstance(error, (FileNotFoundError, NotADirectoryError, LookupError)):
        return user_json(404, BrowserError(code="file_not_found").wire())
    if isinstance(error, (ValueError, PermissionError)) or (
        isinstance(error, OSError) and error.errno == errno.ELOOP
    ):
        return user_json(400, BrowserError(code="file_outside_scope").wire())
    return user_json(503, BrowserError(code="file_host_unreachable").wire())


@dataclass(frozen=True, slots=True)
class UserFiles:
    writes: HostLocalWrites
    principal: OriginPrincipal
    agent: UUID
    workspace: Path | None
    authorize: HostScopeCheck
    policy: LinkedFilePolicy | None = None
    read_reply: ReplyReader | None = None
    alias: int | None = None
    on_attachment_committed: Callable[[], None] | None = None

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
            with self.writes.local_turn_transaction(
                self.agent, write=False, authorize=self.authorize
            ):
                content, modified = read_workspace_document(
                    workspace, query.kind, max_bytes=1 << 20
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
            return user_json(503, BrowserError(code="file_host_unreachable").wire())
        if query.source_item_id is None:
            return await asyncio.to_thread(self._read_workspace, workspace, query)
        return await self._linked_workspace(workspace, query, query.source_item_id)

    async def _linked_workspace(
        self,
        workspace: Path,
        query: HostWorkspaceRead,
        source: str,
    ) -> JSONAnswer:
        if query.mode == "list" or self.policy is None:
            return user_json(400, BrowserError(code="file_outside_scope").wire())
        reply = LinkedReply(self.writes, self.agent, self.authorize, self.read_reply)
        try:
            markdown = await reply.text(source, workspace)
            if markdown is None:
                return user_json(404, BrowserError(code="file_source_unavailable").wire())
            return await asyncio.to_thread(
                self._read_linked, workspace, query, markdown, self.policy
            )
        except NotCurrentHostError:
            raise
        except (LookupError, OSError, RuntimeError, ValueError) as error:
            return _file_failure(error)

    def _read_linked(
        self,
        workspace: Path,
        query: HostWorkspaceRead,
        markdown: str,
        policy: LinkedFilePolicy,
    ) -> JSONAnswer:
        with self.writes.local_turn_transaction(self.agent, write=False, authorize=self.authorize):
            document = None
            for href in query.via:
                document = verify_link_target(policy, workspace, href, markdown, document=document)
                source = read_host_linked_file(
                    workspace,
                    policy,
                    document,
                    query.model_copy(update={"mode": "content"}),
                    alias=self.alias,
                )
                if (
                    not isinstance(source, WorkspaceFileResponse)
                    or source.binary
                    or source.extension not in (".md", ".markdown")
                ):
                    raise ValueError("A nested link requires a readable Markdown source")
                markdown = source.content
            target = verify_link_target(policy, workspace, query.path, markdown, document=document)
            result = read_host_linked_file(workspace, policy, target, query, alias=self.alias)
        return 200, result.model_dump_json().encode(), "application/json"

    def _read_workspace(self, workspace: Path, query: HostWorkspaceRead) -> JSONAnswer:
        with self.writes.local_turn_transaction(self.agent, write=False, authorize=self.authorize):
            try:
                result = read_host_workspace(workspace, query, policy=self.policy)
            except (OSError, ValueError) as error:
                return _file_failure(error)
        return 200, result.model_dump_json().encode(), "application/json"

    async def _attachment(self, raw: bytes) -> JSONAnswer:
        context = UserAttachments(
            self.writes, self.principal, self.agent, self.workspace, self.authorize
        )
        check_quote = partial(
            valid_host_quote,
            self.writes,
            self.principal,
            self.agent,
            authorize=self.authorize,
        )
        try:
            result = await context.apply(raw, check_quote=check_quote)
        except QuoteUnavailableError:
            return user_json(
                409,
                BrowserError(
                    code="quote_unavailable", error="The quoted message is unavailable"
                ).wire(),
            )
        except LookupError:
            return user_json(404, BrowserError(error="attachment is unavailable").wire())
        except OSError:
            return user_json(503, BrowserError(code="file_host_unreachable").wire())
        if isinstance(result, AttachedReceipt):
            if result.result.inserted and self.on_attachment_committed is not None:
                self.on_attachment_committed()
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
