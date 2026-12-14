import asyncio
import errno
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Literal
from uuid import UUID

from base.agents.inbox.owner_write import NotCurrentOwnerError, OriginPrincipal
from base.agents.to_user.document import read_workspace_document
from base.agents.to_user.models import WorkspaceFileResponse
from base.agents.to_user.owner_links import LinkedFilePolicy, verify_link_target
from base.agents.to_user.owner_workspace import (
    OwnerWorkspaceRead,
    WorkspaceDirectoryError,
    WorkspaceFileChangedError,
    normalized_workspace_path,
    read_owner_linked_file,
    read_owner_workspace,
)
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerScopeCheck

from ..peer.operator_attachments import AttachedReceipt, OperatorAttachments, QuoteUnavailableError
from .linked_reply import LinkedReply, ReplyReader
from .operator_contracts import (
    JSONAnswer,
    OperatorWorkspaceDocument,
    operator_json,
    operator_receipt,
)
from .quote_admission import valid_owner_quote


def _file_failure(error: Exception) -> JSONAnswer:
    if isinstance(error, WorkspaceFileChangedError):
        return operator_json(409, {"code": "file_changed"})
    if isinstance(error, WorkspaceDirectoryError):
        return operator_json(400, {"code": "file_is_directory"})
    if isinstance(error, (FileNotFoundError, NotADirectoryError, LookupError)):
        return operator_json(404, {"code": "file_not_found"})
    if isinstance(error, (ValueError, PermissionError)) or (
        isinstance(error, OSError) and error.errno == errno.ELOOP
    ):
        return operator_json(400, {"code": "file_outside_scope"})
    return operator_json(503, {"code": "file_host_unreachable"})


@dataclass(frozen=True, slots=True)
class OperatorFiles:
    writes: OwnerLocalWrites
    principal: OriginPrincipal
    agent: UUID
    generation: int
    workspace: Path | None
    authorize: OwnerScopeCheck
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
        query = OperatorWorkspaceDocument.model_validate_json(raw)
        self._require_agent(query.agent)
        workspace = self.workspace
        if workspace is None:
            return operator_json(503, {"error": "workspace document is unavailable"})
        try:
            with self.writes.local_turn_transaction(
                self.agent, write=False, authorize=self.authorize
            ):
                content, modified = read_workspace_document(
                    workspace, query.kind, max_bytes=1 << 20
                )
        except (OSError, ValueError):
            return operator_json(503, {"error": "workspace document is unavailable"})
        return operator_json(
            200,
            {"content": content, "modified_at": None if modified is None else modified.isoformat()},
        )

    async def _workspace(self, raw: bytes) -> JSONAnswer:
        query = OwnerWorkspaceRead.model_validate_json(raw)
        self._require_agent(query.agent)
        workspace = self.workspace
        if workspace is None:
            return operator_json(503, {"code": "file_host_unreachable"})
        if query.source_item_id is None:
            return await asyncio.to_thread(self._read_workspace, workspace, query)
        return await self._linked_workspace(workspace, query, query.source_item_id)

    async def _linked_workspace(
        self,
        workspace: Path,
        query: OwnerWorkspaceRead,
        source: str,
    ) -> JSONAnswer:
        if query.mode == "list" or self.policy is None:
            return operator_json(400, {"code": "file_outside_scope"})
        reply = LinkedReply(
            self.writes, self.agent, self.generation, self.authorize, self.read_reply
        )
        try:
            markdown = await reply.text(source, workspace)
            if markdown is None:
                return operator_json(404, {"code": "file_source_unavailable"})
            return await asyncio.to_thread(
                self._read_linked, workspace, query, markdown, self.policy
            )
        except NotCurrentOwnerError:
            raise
        except (LookupError, OSError, RuntimeError, ValueError) as error:
            return _file_failure(error)

    def _read_linked(
        self,
        workspace: Path,
        query: OwnerWorkspaceRead,
        markdown: str,
        policy: LinkedFilePolicy,
    ) -> JSONAnswer:
        with self.writes.local_turn_transaction(
            self.agent, write=False, authorize=self.authorize
        ) as (_, state):
            if state.placement.generation != self.generation:
                return operator_json(409, {"code": "file_generation_changed"})
            document = None
            for href in query.via:
                document = verify_link_target(
                    policy, workspace, href, markdown, legacy_alias=self.alias, document=document
                )
                source = read_owner_linked_file(
                    workspace,
                    policy.user_home,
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
            target = verify_link_target(
                policy, workspace, query.path, markdown, legacy_alias=self.alias, document=document
            )
            result = read_owner_linked_file(
                workspace, policy.user_home, target, query, alias=self.alias
            )
        return 200, result.model_dump_json().encode(), "application/json"

    def _read_workspace(self, workspace: Path, query: OwnerWorkspaceRead) -> JSONAnswer:
        with self.writes.local_turn_transaction(
            self.agent, write=False, authorize=self.authorize
        ) as (_, state):
            if state.placement.generation != self.generation:
                return operator_json(409, {"code": "file_generation_changed"})
            try:
                if self.policy is not None:
                    parts = normalized_workspace_path(workspace, query.path)
                    self.policy.require_ordinary(workspace.joinpath(*parts), workspace)
                result = read_owner_workspace(workspace, query)
            except (OSError, ValueError) as error:
                return _file_failure(error)
        return 200, result.model_dump_json().encode(), "application/json"

    async def _attachment(self, raw: bytes) -> JSONAnswer:
        context = OperatorAttachments(
            self.writes, self.principal, self.agent, self.generation, self.workspace, self.authorize
        )
        check_quote = partial(
            valid_owner_quote,
            self.writes,
            self.principal,
            self.agent,
            self.generation,
            authorize=self.authorize,
        )
        try:
            result = await context.apply(raw, check_quote=check_quote)
        except QuoteUnavailableError:
            return operator_json(
                409,
                {
                    "code": "quote_unavailable",
                    "error": "The quoted message is unavailable",
                },
            )
        except LookupError:
            return operator_json(404, {"error": "attachment is unavailable"})
        except OSError:
            return operator_json(503, {"code": "file_host_unreachable"})
        if isinstance(result, AttachedReceipt):
            if result.result.inserted and self.on_attachment_committed is not None:
                self.on_attachment_committed()
            return operator_json(
                200,
                {
                    **operator_receipt(result.result.receipt),
                    "inserted": result.result.inserted,
                    "attachment_payload": result.payload,
                },
            )
        return 200, result.model_dump_json().encode(), "application/json"

    def _require_agent(self, agent: UUID) -> None:
        if agent != self.agent:
            raise ValueError("operator file request targets a different Agent")
