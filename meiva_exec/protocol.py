# meiva:note
# The Execution Host's frames: one JSON object per line, the same shape the deleted
# `base/sessions/exec_host/protocol.py` used (`encode` / `decode_object`, a line bound).
#
# Two kinds of connection carry them, both socketpairs with no filesystem endpoint:
# - E7, host <-> Execution Host (control): `harness` (with the E8 end attached as SCM_RIGHTS),
#   `harness_gone`, `spawned`, `release`, `refuse`, and each unit's `exited` again.
# - E8, harness <-> Execution Host (runs): `run`, `cancel`, `output`, `exited`.
#
# Decoding is closed: an unknown `type`, a missing field or a value of the wrong type is a
# `FrameError`, and the reader drops the connection rather than guessing.
# meiva:link meiva_exec/README.md

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

MAX_FRAME_BYTES = 4 << 20


class FrameError(ValueError):
    pass


# meiva:note
# Why a unit stopped. `budget` and `pressure` belong to the memory guard (E2); this release never
# reports them, but the vocabulary is the wire contract, so it is closed now.
class KilledBy(StrEnum):
    NONE = "none"
    CANCEL = "cancel"
    TIMEOUT = "timeout"
    BUDGET = "budget"
    PRESSURE = "pressure"
    EXEC_LOST = "exec_lost"


# meiva:note
# The closed set of unit kinds. Each kind names one module the Execution Host runs with its own
# interpreter (`decisions.unit_argv`); a caller sends data, never argv. `schedule_run` joins
# with its E7 `schedule` frame.
class UnitKind(StrEnum):
    EXEC_RUN = "exec_run"


class StartErrorKind(StrEnum):
    SPAWN_FAILED = "spawn_failed"
    EDITABLE_INSTALL_POISONED = "editable_install_poisoned"
    EDITABLE_INSTALL_UNINSPECTABLE = "editable_install_uninspectable"
    DUPLICATE_UNIT = "duplicate_unit"


@dataclass(frozen=True)
class StartError:
    kind: StartErrorKind
    message: str
    violations: tuple[str, ...] = ()


# E8 harness -> Execution Host
@dataclass(frozen=True)
class Run:
    unit_id: str
    request_path: str
    result_path: str
    cwd: str
    env: Mapping[str, str] = field(repr=False)
    timeout_s: float


@dataclass(frozen=True)
class Cancel:
    unit_id: str


# E8 Execution Host -> harness
@dataclass(frozen=True)
class Output:
    unit_id: str
    text: str


# meiva:note
# The end of one unit, on E8 to its submitter and on E7 to the host. `returncode` is None when
# no process ran (`start_error`) or none was reaped (`exec_lost`). `peak_footprint_mb` stays None
# until the memory sampler (E2) measures it.
@dataclass(frozen=True)
class Exited:
    unit_id: str
    returncode: int | None
    killed_by: KilledBy
    peak_footprint_mb: float | None = None
    start_error: StartError | None = None


# E7 host -> Execution Host
@dataclass(frozen=True)
class Harness:
    agent: str


@dataclass(frozen=True)
class HarnessGone:
    agent: str


@dataclass(frozen=True)
class Release:
    unit_id: str


@dataclass(frozen=True)
class Refuse:
    unit_id: str


# E7 Execution Host -> host (the unit's `Exited` follows on E7 as well)
@dataclass(frozen=True)
class Spawned:
    agent: str
    unit_id: str
    pid: int


type RunFrame = Run | Cancel
type RunReply = Output | Exited
type ControlFrame = Harness | HarnessGone | Release | Refuse
type ControlReply = Spawned | Exited
type Frame = RunFrame | RunReply | ControlFrame | ControlReply


def encode(frame: Frame) -> bytes:
    return (json.dumps(_to_wire(frame), ensure_ascii=False) + "\n").encode("utf-8")


def _start_error_wire(error: StartError | None) -> dict[str, object] | None:
    if error is None:
        return None
    return {
        "kind": error.kind.value,
        "message": error.message,
        "violations": list(error.violations),
    }


def _to_wire(frame: Frame) -> dict[str, object]:
    match frame:
        case Run():
            return {
                "type": "run",
                "unit_id": frame.unit_id,
                "request_path": frame.request_path,
                "result_path": frame.result_path,
                "cwd": frame.cwd,
                "env": dict(frame.env),
                "timeout_s": frame.timeout_s,
            }
        case Cancel():
            return {"type": "cancel", "unit_id": frame.unit_id}
        case Output():
            return {"type": "output", "unit_id": frame.unit_id, "text": frame.text}
        case Exited():
            return {
                "type": "exited",
                "unit_id": frame.unit_id,
                "returncode": frame.returncode,
                "killed_by": frame.killed_by.value,
                "peak_footprint_mb": frame.peak_footprint_mb,
                "start_error": _start_error_wire(frame.start_error),
            }
        case Harness():
            return {"type": "harness", "agent": frame.agent}
        case HarnessGone():
            return {"type": "harness_gone", "agent": frame.agent}
        case Release():
            return {"type": "release", "unit_id": frame.unit_id}
        case Refuse():
            return {"type": "refuse", "unit_id": frame.unit_id}
        case Spawned():
            return {
                "type": "spawned",
                "agent": frame.agent,
                "unit_id": frame.unit_id,
                "pid": frame.pid,
            }


def decode_object(line: bytes) -> dict[str, object]:
    try:
        value = object_of(json.loads, line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise FrameError(f"frame is not JSON: {error}") from error
    if not is_object_dict(value):
        raise FrameError("frame is not a JSON object")
    return value


class _Fields:
    def __init__(self, raw: dict[str, object], kind: str, names: frozenset[str]) -> None:
        unknown = raw.keys() - names - {"type"}
        if unknown:
            raise FrameError(f"{kind} frame has unknown fields {sorted(unknown)}")
        self.raw = raw
        self.kind = kind

    def text(self, name: str) -> str:
        value = self.raw.get(name)
        if not isinstance(value, str) or (not value and name != "text"):
            raise FrameError(f"{self.kind}.{name} must be a non-empty string")
        return value

    def integer(self, name: str) -> int:
        value = self.raw.get(name)
        if not isinstance(value, int) or isinstance(value, bool):
            raise FrameError(f"{self.kind}.{name} must be an integer")
        return value

    def optional_integer(self, name: str) -> int | None:
        return None if self.raw.get(name) is None else self.integer(name)

    def number(self, name: str) -> float:
        value = self.raw.get(name)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
            raise FrameError(f"{self.kind}.{name} must be a positive number")
        return float(value)

    def optional_number(self, name: str) -> float | None:
        value = self.raw.get(name)
        if value is None:
            return None
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise FrameError(f"{self.kind}.{name} must be a number")
        return float(value)

    def killed_by(self) -> KilledBy:
        value = self.text("killed_by")
        try:
            return KilledBy(value)
        except ValueError as error:
            raise FrameError(f"{self.kind}.killed_by {value!r} is unknown") from error

    def env(self) -> dict[str, str]:
        value = self.raw.get("env")
        if not is_object_dict(value) or not all(isinstance(v, str) for v in value.values()):
            raise FrameError(f"{self.kind}.env must map names to strings")
        return {key: str(item) for key, item in value.items()}

    def start_error(self) -> StartError | None:
        value = self.raw.get("start_error")
        if value is None:
            return None
        if not is_object_dict(value):
            raise FrameError(f"{self.kind}.start_error must be an object")
        fields = _Fields(value, "start_error", frozenset({"kind", "message", "violations"}))
        try:
            kind = StartErrorKind(fields.text("kind"))
        except ValueError as error:
            raise FrameError(f"start_error.kind {value.get('kind')!r} is unknown") from error
        violations = value.get("violations")
        if not is_object_list(violations):
            raise FrameError("start_error.violations must be a list of strings")
        texts = tuple(v for v in violations if isinstance(v, str))
        if len(texts) != len(violations):
            raise FrameError("start_error.violations must be a list of strings")
        return StartError(kind, fields.text("message"), texts)


_NAMES: dict[str, frozenset[str]] = {
    "run": frozenset({"unit_id", "request_path", "result_path", "cwd", "env", "timeout_s"}),
    "cancel": frozenset({"unit_id"}),
    "output": frozenset({"unit_id", "text"}),
    "exited": frozenset({"unit_id", "returncode", "killed_by", "peak_footprint_mb", "start_error"}),
    "harness": frozenset({"agent"}),
    "harness_gone": frozenset({"agent"}),
    "release": frozenset({"unit_id"}),
    "refuse": frozenset({"unit_id"}),
    "spawned": frozenset({"agent", "unit_id", "pid"}),
}


def decode(line: bytes) -> Frame:
    raw = decode_object(line)
    kind = raw.get("type")
    if not isinstance(kind, str) or kind not in _NAMES:
        raise FrameError(f"unknown frame type {kind!r}")
    f = _Fields(raw, kind, _NAMES[kind])
    match kind:
        case "run":
            return Run(
                f.text("unit_id"),
                f.text("request_path"),
                f.text("result_path"),
                f.text("cwd"),
                f.env(),
                f.number("timeout_s"),
            )
        case "cancel":
            return Cancel(f.text("unit_id"))
        case "output":
            return Output(f.text("unit_id"), f.text("text"))
        case "exited":
            return Exited(
                f.text("unit_id"),
                f.optional_integer("returncode"),
                f.killed_by(),
                f.optional_number("peak_footprint_mb"),
                f.start_error(),
            )
        case "harness":
            return Harness(f.text("agent"))
        case "harness_gone":
            return HarnessGone(f.text("agent"))
        case "release":
            return Release(f.text("unit_id"))
        case "refuse":
            return Refuse(f.text("unit_id"))
        case _:
            return Spawned(f.text("agent"), f.text("unit_id"), f.integer("pid"))
