# meiva:note
# Agent cross-machine transfer wire contracts: the public CLI-to-gateway REST request and
# response, the gateway-to-source-runner binary workspace export request and bundle manifest, and
# the four `POST /ops` envelopes that prepare, import, finalize and abort a target workspace.
# meiva:link gateway/agents/docs/agent-transfer.md

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from base.agents.messages.envelope import validate_source
from base.api_contracts.caller_identity import CallerIdentity, is_caller_source


# meiva:note
# `POST /api/agents/{id}/transfer` request body.
#
# `to_machine` names the destination `agent-runner` machine. `source` defaults to `"user"` and is
# validated against `validate_source` so the wake prompt dispatched at cutover carries a valid
# claim-side provenance string. `message`, when given, must be non-blank after trimming.
class TransferAgentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to_machine: str = Field(min_length=1, max_length=64)
    source: str = Field(default="user", min_length=1, max_length=64)
    message: str | None = Field(default=None, min_length=1, max_length=4096)
    operation_key: str = Field(min_length=1, max_length=128)

    @field_validator("to_machine")
    @classmethod
    def _check_to_machine(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("to_machine cannot be blank")
        return stripped

    @field_validator("source")
    @classmethod
    def _check_source(cls, value: str) -> str:
        if is_caller_source(value):
            CallerIdentity.from_source(value)
        validate_source(value)
        return value

    @field_validator("message")
    @classmethod
    def _check_message(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("message cannot be blank")
        return stripped


# meiva:note
# `POST /api/agents/{id}/transfer` response receipt after cutover commits.
class TransferAgentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: int
    from_machine: str
    to_machine: str
    status: Literal["transferred"] = "transferred"
    agent_status: Literal["idling"]
    files_transferred: int
    bytes_transferred: int
    killed_shell_sessions: list[int] = Field(default_factory=list[int])
    harnesses_not_transferred: list[str] = Field(default_factory=list[str])
    transfer_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


# meiva:note
# Tiny JSON request body (`< 1 KiB`, inside the 64 KiB `agent-ops` body limit) sent by the gateway
# to `POST /workspace/export` on the source runner. Carries agent_id and transfer_id so the source
# runner verifies the agent is still terminated and unmoved on this host before killing local shells
# and packing `<home>/workspaces/<agent_id>`.
class WorkspaceExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: int = Field(gt=0)
    transfer_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    repair_history: bool = False


# meiva:note
# One filesystem entry inside a transferred workspace bundle manifest.
#
# Regular files verify `size` and `sha256`; symlinks verify `link_target`; directories verify type
# and POSIX permission bits (`mode`). Special files (FIFOs, sockets, device nodes) are refused at
# export time.
class WorkspaceManifestEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    relpath: str = Field(min_length=1)
    kind: Literal["dir", "file", "symlink"]
    mode: int = Field(ge=0, le=0o7777)
    size: int = Field(ge=0)
    sha256: str | None = None
    link_target: str | None = None


# meiva:note
# Serialized external-harness transcript file preserved across machine transfer.
class HarnessTransferFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    relpath: str = Field(min_length=1)
    content_b64: str


# meiva:note
# Serialized external-harness session record and underlying transcript files packed inside
# the workspace transfer manifest. `history_only` marks an earlier epoch's session: its transcript
# files come along for the timeline, its record and resume state do not.
class HarnessTransferPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    history_only: bool = False
    harness: str = Field(min_length=1)
    session_record: dict[str, object]
    files: list[HarnessTransferFile] = Field(default_factory=list[HarnessTransferFile])
    extra: dict[str, object] = Field(default_factory=dict[str, object])


# meiva:note
# Header manifest embedded inside a framed `MEIVA_WS_V1` workspace export stream.
class PreparationJournalFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    epoch: int = Field(ge=0)
    name: str = Field(pattern=r"^[0-9a-f]{64}\.json$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    content_b64: str


class HistoricalRecordSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    binding_id: UUID
    revision: int
    harness: Literal["claude_code", "codex", "antigravity"]
    session_id: str
    record_revision: str
    locator: str
    epoch_start: int = Field(ge=0)
    start_anchor_digest: str
    handoff_end: int = Field(ge=0)
    handoff_anchor_digest: str
    complete_position: int = Field(ge=0)
    anchor_digest: str
    clone_floor_ref: str | None
    timing_locator: str | None
    input_locator: str | None


class HistoricalRecordSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: HistoricalRecordSource
    record_b64: str
    compressed: bool = False
    input_ledger_b64: str | None = None
    input_locations_b64: str | None = None
    timing_b64: str | None = None
    fork_floor: int | None = None


class HistoricalRecordMove(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: HistoricalRecordSource
    locator: str
    clone_floor_ref: str | None
    timing_locator: str | None
    input_locator: str | None


class HistoryRepairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_machine: str = Field(min_length=1, max_length=64)
    dry_run: bool = False


class HistoryRepairResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_machine: str
    to_machine: str
    bindings: list[UUID]
    dry_run: bool


class HistoryRepairTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_machine: str = Field(min_length=1, max_length=64)
    placement_revision: int = Field(ge=0)


class WorkspaceBundleManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    agent_id: int = Field(gt=0)
    transfer_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    source_machine: str = Field(min_length=1)
    entries: list[WorkspaceManifestEntry]
    files_count: int = Field(ge=0)
    total_file_bytes: int = Field(ge=0)
    tar_bytes: int = Field(ge=0)
    tar_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    killed_shell_sessions: list[int] = Field(default_factory=list[int])
    harness_transfers: list[HarnessTransferPayload] = Field(
        default_factory=list[HarnessTransferPayload]
    )
    harnesses_not_transferred: list[str] = Field(default_factory=list[str])
    historical_records: list[HistoricalRecordSnapshot] = Field(
        default_factory=list[HistoricalRecordSnapshot]
    )
    preparation_journal: list[PreparationJournalFile] = Field(
        default_factory=list[PreparationJournalFile]
    )


class WorkspaceTransferPreparePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: int = Field(gt=0)
    transfer_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class WorkspaceTransferPrepareResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    machine: str
    workspace_dir: str
    had_existing_workspace: bool


class WorkspaceTransferImportPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: int = Field(gt=0)
    transfer_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    bundle_path: str | None = Field(default=None, min_length=1)
    bundle_bytes: int = Field(ge=0)
    bundle_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    history_repair: HistoryRepairTarget | None = None


class WorkspaceTransferImportResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    machine: str
    workspace_dir: str
    files_transferred: int
    bytes_transferred: int
    historical_bindings: list[UUID] = Field(default_factory=list[UUID])


class WorkspaceTransferFinalizePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: int = Field(gt=0)
    transfer_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    role: Literal["source", "target"]
    harnesses: list[str] = Field(default_factory=list[str])


class WorkspaceTransferFinalizeResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    machine: str
    cleaned: bool


class WorkspaceTransferAbortPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: int = Field(gt=0)
    transfer_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class WorkspaceTransferAbortResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    machine: str
    restored_previous: bool


class WorkspaceTransferSealPayload(WorkspaceTransferPreparePayload):
    source: str


class WorkspaceTransferLaunchPayload(WorkspaceTransferPreparePayload):
    source: str
    prompt: str
