# meiva:note
# Exec-subprocess protocol — closed request/result/launch envelopes and typed (de)serialization
# shared by the parent (`meiva_harness/agent/graph/exec/_subprocess.py`) and child (`meiva_harness/agent/execution/child.py`).

from __future__ import annotations

import base64
import contextlib
import json
import os
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)

from base.api_contracts.runtime.agent.identity import AgentIdentity
from base.api_contracts.runtime.execution.operation_ids import ExecutionIdentity
from base.host.atomic_io import write_bytes_atomic
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.log import logger
from meiva_harness.agent.execution.result_kind import RESULT_KINDS, ResultKind
from meiva_harness.history.checkpoint_serde import STATIC_CHECKPOINT_MSGPACK_TYPES

REQUEST_VERSION = 2
RESULT_VERSION = 3

MAX_ENVELOPE_BYTES = 64 * 1024 * 1024
STALE_FILE_AGE_S = 3600.0
_NO_AGENT_DIRNAME = "_no_agent_"


# meiva:note
# The pair `JsonPlusSerializer.dumps_typed` answers, checked rather than declared: langgraph leaves
# the method unannotated, so this validator is what turns its `Any` into a real tuple.
_TYPED_BLOB = TypeAdapter(tuple[str, bytes])


# meiva:note
# Lazily build the typed-blob serializer using the same msgpack allowlist as the checkpointer.
def dumps_typed(obj: object) -> tuple[str, bytes]:
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    serde = JsonPlusSerializer(allowed_msgpack_modules=STATIC_CHECKPOINT_MSGPACK_TYPES)
    return _TYPED_BLOB.validate_python(object_of(serde.dumps_typed, obj))


def loads_typed(data: tuple[str, bytes]) -> object:
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    serde = JsonPlusSerializer(allowed_msgpack_modules=STATIC_CHECKPOINT_MSGPACK_TYPES)
    return object_of(serde.loads_typed, data)


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def _is_none(value: object) -> bool:
    return value is None


# meiva:note
# What the parent hands the child about the process it runs in, so the child reads no `.env` and
# boots no configuration for these facts. `machine` is the node's name; `settings` is the
# agent's resolved overlay (framework pins and plugin pins), the map that used to ride the
# `MEIVA_AGENT_CONFIG_OVERLAY` environment variable. Secrets never ride here: the child reads the
# host credentials file named by host.json through its SDK boot.
class IdentityDescription(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    agent_id: Annotated[UUID, Field(strict=False)] | None
    owns_loop: bool
    actor: str | None
    workspace: Annotated[Path, Field(strict=False)] | None

    def identity(self) -> AgentIdentity:
        return AgentIdentity(
            agent_id=self.agent_id,
            owns_loop=self.owns_loop,
            actor=self.actor,
            workspace=self.workspace,
        )


class ContextDescription(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    identity: IdentityDescription


def describe_context(identity: AgentIdentity) -> dict[str, object]:
    """Serialize the validated identity facts carried by an exec request."""
    return ContextDescription(
        identity=IdentityDescription(
            agent_id=identity.agent_id,
            owns_loop=identity.owns_loop,
            actor=identity.actor,
            workspace=identity.workspace,
        )
    ).model_dump(mode="json")


class ExecLaunch(_Wire):
    machine: str
    settings: dict[str, object]


class RequestEnvelope(_Wire):
    v: int
    code: str
    agent_id: UUID | None
    context: ContextDescription
    timeout_s: float
    launch: ExecLaunch
    execution_uid: UUID | None = Field(default=None, exclude_if=_is_none)
    execution_issued_at: datetime | None = Field(default=None, exclude_if=_is_none)
    state_tag: str | None = Field(default=None, exclude_if=_is_none)
    state_b64: str | None = Field(default=None, exclude_if=_is_none)

    @field_validator("v")
    @classmethod
    def _version(cls, value: int) -> int:
        if value != REQUEST_VERSION:
            raise ValueError(
                f"exec request envelope version {value!r} != {REQUEST_VERSION} "
                "(stale file or version skew between agent and exec child)"
            )
        return value

    @model_validator(mode="after")
    def _optional_fields(self) -> Self:
        if self.execution_issued_at is not None and self.execution_uid is None:
            raise ValueError(
                "exec request envelope carries execution_issued_at without execution_uid"
            )
        if (self.state_tag is None) != (self.state_b64 is None):
            raise ValueError("exec request envelope requires state_tag and state_b64 together")
        return self


class ResultEnvelope(_Wire):
    v: int
    kind: ResultKind
    lifecycle_type: str | None
    compact_summary: str | None
    exc_type: str | None
    exc_msg: str | None
    agent_traceback: str | None
    full_traceback: str | None
    code_reached: bool | None
    state_update_error: str | None
    sdk_calls: list[dict[str, object]] | None
    update_tag: str | None = Field(default=None, exclude_if=_is_none)
    update_b64: str | None = Field(default=None, exclude_if=_is_none)

    @field_validator("v")
    @classmethod
    def _version(cls, value: int) -> int:
        if value != RESULT_VERSION:
            raise ValueError(f"exec result envelope version {value!r} != {RESULT_VERSION}")
        return value

    @field_validator("kind", mode="before")
    @classmethod
    def _kind(cls, value: object) -> object:
        if not isinstance(value, str) or value not in RESULT_KINDS:
            raise ValueError(f"exec result envelope has unknown kind {value!r}")
        return value

    @model_validator(mode="after")
    def _update_pair(self) -> Self:
        if (self.update_tag is None) != (self.update_b64 is None):
            raise ValueError("exec result envelope requires update_tag and update_b64 together")
        return self


@dataclass
class RequestPayload:
    code: str
    context: ContextDescription
    timeout_s: float
    state: dict[str, object] | None
    launch: ExecLaunch
    state_raw: tuple[str, bytes] | None = None
    execution_identity: ExecutionIdentity | None = None

    @property
    def agent_id(self) -> UUID | None:
        return self.context.identity.agent_id

    def materialize_state(self) -> dict[str, object] | None:
        if self.state_raw is None:
            return self.state
        if self.state is None:
            decoded = loads_typed(self.state_raw)
            if not is_object_dict(decoded):
                raise ValueError(
                    f"exec request state blob decoded to {type(decoded).__name__}, expected dict"
                )
            self.state = decoded
        return self.state


@dataclass
class ResultPayload:
    kind: ResultKind
    lifecycle_type: str | None = None
    compact_summary: str | None = None
    exc_type: str | None = None
    exc_msg: str | None = None
    agent_traceback: str | None = None
    full_traceback: str | None = None
    code_reached: bool | None = None
    state_update: dict[str, object] | None = None
    state_update_error: str | None = None
    sdk_calls: list[dict[str, object]] | None = None


# meiva:note
# The request envelope path of one exec call; `request_id` is that call's own identity.
def make_request_path(exec_dir: Path, agent_id: UUID | None, *, request_id: UUID) -> Path:
    return _agent_dir(exec_dir, agent_id) / f"req-{request_id.hex}.json"


# meiva:note
# The result envelope path of one exec call; `result_id` is that call's own identity.
def make_result_path(exec_dir: Path, agent_id: UUID | None, *, result_id: UUID) -> Path:
    return _agent_dir(exec_dir, agent_id) / f"res-{result_id.hex}.json"


def _agent_dir(exec_dir: Path, agent_id: UUID | None) -> Path:
    d = exec_dir / (str(agent_id) if agent_id is not None else _NO_AGENT_DIRNAME)
    d.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        d.chmod(0o700)
    return d


# meiva:note
# Remove the result files and write scratch an exec left over an hour before `now`. Request
# envelopes stay: a dead call's request is evidence of what it was asked to run.
def prune_stale(exec_dir: Path, agent_id: UUID | None, *, now: datetime) -> None:
    agent_dir = _agent_dir(exec_dir, agent_id)
    cutoff = now.timestamp() - STALE_FILE_AGE_S
    for path in (*agent_dir.glob("*.json"), *agent_dir.glob(".*.tmp")):
        if path.name.startswith("req-"):
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except FileNotFoundError:
            continue


def write_request(
    path: Path,
    *,
    code: str,
    context: Mapping[str, object],
    timeout_s: float,
    state: Mapping[str, object] | None,
    launch: ExecLaunch,
    execution_identity: ExecutionIdentity | None = None,
) -> None:
    started_at = time.perf_counter()
    description = ContextDescription.model_validate(context)
    state_tag = None
    state_b64 = None
    if state is not None:
        tag, blob = dumps_typed(state)
        state_tag = tag
        state_b64 = base64.b64encode(blob).decode("ascii")
    envelope = RequestEnvelope(
        v=REQUEST_VERSION,
        code=code,
        agent_id=description.identity.agent_id,
        context=description,
        timeout_s=timeout_s,
        launch=launch,
        execution_uid=None if execution_identity is None else execution_identity.uid,
        execution_issued_at=(None if execution_identity is None else execution_identity.issued_at),
        state_tag=state_tag,
        state_b64=state_b64,
    )
    _write_json(path, envelope.model_dump(mode="json"))
    _log_envelope_transfer("request", "write", path, started_at)


# meiva:note
# Read a request whose transfer event is reported later, by the returned callable. The child needs
# the request's launch block before it can attach its event sink, so its read precedes the sink;
# the event still carries the size and parse time measured at the read.
def read_request_deferring_report(path: Path) -> tuple[RequestPayload, Callable[[], None]]:
    started_at = time.perf_counter()
    envelope = RequestEnvelope.model_validate_json(_read_text(path))
    context = envelope.context
    acting_agent_id = context.identity.agent_id
    if envelope.agent_id != acting_agent_id:
        raise ValueError(
            f"exec request envelope names agent {envelope.agent_id!r} but its context acts as "
            f"{acting_agent_id!r}"
        )
    state_raw = None
    if envelope.state_b64 is not None:
        if envelope.state_tag is None:
            raise ValueError("exec request envelope requires state_tag and state_b64 together")
        state_raw = (envelope.state_tag, base64.b64decode(envelope.state_b64))
    execution_identity = None
    if envelope.execution_uid is not None:
        execution_identity = ExecutionIdentity(envelope.execution_uid, envelope.execution_issued_at)
    payload = RequestPayload(
        code=envelope.code,
        context=context,
        timeout_s=envelope.timeout_s,
        state=None,
        launch=envelope.launch,
        state_raw=state_raw,
        execution_identity=execution_identity,
    )
    return payload, _transfer_report("request", "read", path, started_at)


def _result_fields(payload: ResultPayload) -> dict[str, object]:
    return {
        "v": RESULT_VERSION,
        "kind": payload.kind,
        "lifecycle_type": payload.lifecycle_type,
        "compact_summary": payload.compact_summary,
        "exc_type": payload.exc_type,
        "exc_msg": payload.exc_msg,
        "agent_traceback": payload.agent_traceback,
        "full_traceback": payload.full_traceback,
        "code_reached": payload.code_reached,
        "state_update_error": payload.state_update_error,
        "sdk_calls": payload.sdk_calls,
    }


def write_result(path: Path, payload: ResultPayload) -> None:
    if payload.kind not in RESULT_KINDS:
        raise ValueError(f"unknown result kind {payload.kind!r}")
    started_at = time.perf_counter()
    fields = _result_fields(payload)
    if payload.state_update is not None:
        tag, blob = dumps_typed(payload.state_update)
        fields["update_tag"] = tag
        fields["update_b64"] = base64.b64encode(blob).decode("ascii")
    envelope = ResultEnvelope.model_validate(fields)
    _write_json(path, envelope.model_dump(mode="json"))
    _log_envelope_transfer("result", "write", path, started_at)


# meiva:note
# The crash-path writer: stdlib only (no Pydantic validation, atomic replacement or logging), so a
# failing primary writer still leaves a readable crashed envelope. It shares RESULT_VERSION and
# the result field builder with `write_result`, and writes no state update.
def write_result_stdlib(path: Path, payload: ResultPayload) -> None:
    if payload.state_update is not None:
        raise ValueError("the stdlib result writer cannot serialize a state update")
    fd: int | None = None
    try:
        data = _envelope_bytes(path, _result_fields(payload))
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with contextlib.suppress(OSError):
            path.chmod(0o600)
        stream = os.fdopen(fd, "wb")
        fd = None
        with stream:
            stream.write(data)
    except BaseException as write_exc:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            path.unlink()
        with contextlib.suppress(OSError, ValueError):
            sys.stderr.write(
                "exec child could not write crash result envelope: "
                f"{type(write_exc).__name__}: {write_exc}\n"
            )
            sys.stderr.flush()


def read_result(path: Path) -> ResultPayload:
    started_at = time.perf_counter()
    envelope = ResultEnvelope.model_validate_json(_read_text(path))
    state_update: dict[str, object] | None = None
    if envelope.update_b64 is not None:
        if envelope.update_tag is None:
            raise ValueError("exec result envelope requires update_tag and update_b64 together")
        decoded = loads_typed((envelope.update_tag, base64.b64decode(envelope.update_b64)))
        if not is_object_dict(decoded):
            raise ValueError(
                f"exec result update blob decoded to {type(decoded).__name__}, expected dict"
            )
        state_update = decoded
    payload = ResultPayload(
        kind=envelope.kind,
        lifecycle_type=envelope.lifecycle_type,
        compact_summary=envelope.compact_summary,
        exc_type=envelope.exc_type,
        exc_msg=envelope.exc_msg,
        agent_traceback=envelope.agent_traceback,
        full_traceback=envelope.full_traceback,
        code_reached=envelope.code_reached,
        state_update=state_update,
        state_update_error=envelope.state_update_error,
        sdk_calls=envelope.sdk_calls,
    )
    _log_envelope_transfer("result", "read", path, started_at)
    return payload


def _log_envelope_transfer(
    envelope: Literal["request", "result"],
    op: Literal["read", "write"],
    path: Path,
    started_at: float,
) -> None:
    _transfer_report(envelope, op, path, started_at)()


def _transfer_report(
    envelope: Literal["request", "result"],
    op: Literal["read", "write"],
    path: Path,
    started_at: float,
) -> Callable[[], None]:
    size_bytes = path.stat().st_size
    serialize_ms = (time.perf_counter() - started_at) * 1000
    return lambda: _emit_envelope_transfer(envelope, op, size_bytes, serialize_ms)


def _emit_envelope_transfer(
    envelope: Literal["request", "result"],
    op: Literal["read", "write"],
    size_bytes: int,
    serialize_ms: float,
) -> None:
    logger.info(
        "[exec envelope] {op} {envelope} size_bytes={size_bytes} serialize_ms={serialize_ms:.1f}",
        event="exec_envelope",
        envelope=envelope,
        op=op,
        size_bytes=size_bytes,
        serialize_ms=serialize_ms,
    )


def _check_ceiling(path: Path, size_bytes: int) -> None:
    if size_bytes > MAX_ENVELOPE_BYTES:
        raise ValueError(
            f"exec envelope {path} is {size_bytes} bytes, over the {MAX_ENVELOPE_BYTES} "
            "ceiling — this state snapshot or result delta is over the exec envelope limit; "
            "compact the conversation"
        )


def _envelope_bytes(path: Path, envelope: Mapping[str, object]) -> bytes:
    data = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
    _check_ceiling(path, len(data))
    return data


def _write_json(path: Path, envelope: Mapping[str, object]) -> None:
    write_bytes_atomic(
        path,
        _envelope_bytes(path, envelope),
        mode=0o600,
        suppress_cleanup_error=True,
    )


def _read_text(path: Path) -> str:
    _check_ceiling(path, path.stat().st_size)
    return path.read_text(encoding="utf-8")
