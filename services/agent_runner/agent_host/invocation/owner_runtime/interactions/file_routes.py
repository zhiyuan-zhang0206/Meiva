import asyncio
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Literal
from uuid import UUID

from base.agents.inbox.owner_write import OriginPrincipal
from base.agents.to_user.document import read_workspace_document
from base.agents.to_user.owner_workspace import (
    OwnerWorkspaceRead,
    WorkspaceFileChangedError,
    read_owner_workspace,
)
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.agent_host.invocation.owner_turn_types import OwnerScopeCheck

from ..peer.operator_attachments import AttachedReceipt, OperatorAttachments, QuoteUnavailableError
from .operator_contracts import (
    JSONAnswer,
    OperatorWorkspaceDocument,
    operator_json,
    operator_receipt,
)
from .quote_admission import valid_owner_quote


@dataclass(frozen=True, slots=True)
class OperatorFiles:
    writes: OwnerLocalWrites
    turns: OwnerTurnExecutor
    principal: OriginPrincipal
    agent: UUID
    generation: int
    workspace: Path | None
    authorize: OwnerScopeCheck

    async def respond(
        self, action: Literal["workspace_document", "workspace_files", "attachment"], raw: bytes
    ) -> JSONAnswer:
        if action == "workspace_document":
            return await asyncio.to_thread(self._read_document, raw)
        if action == "workspace_files":
            return await asyncio.to_thread(self._read_workspace, raw)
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

    def _read_workspace(self, raw: bytes) -> JSONAnswer:
        query = OwnerWorkspaceRead.model_validate_json(raw)
        self._require_agent(query.agent)
        workspace = self.workspace
        if workspace is None:
            return operator_json(503, {"error": "workspace is unavailable"})
        with self.writes.local_turn_transaction(self.agent, write=False, authorize=self.authorize):
            try:
                result = read_owner_workspace(workspace, query)
            except WorkspaceFileChangedError:
                return operator_json(409, {"error": "workspace file changed"})
            except (OSError, ValueError):
                return operator_json(404, {"error": "workspace entry is unavailable"})
        return 200, result.model_dump_json().encode(), "application/json"

    async def _attachment(self, raw: bytes) -> JSONAnswer:
        context = OperatorAttachments(
            self.writes, self.principal, self.agent, self.generation, self.workspace, self.authorize
        )
        check_quote = partial(
            valid_owner_quote,
            self.writes,
            self.turns,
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
            return operator_json(503, {"error": "workspace is unavailable"})
        if isinstance(result, AttachedReceipt):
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
