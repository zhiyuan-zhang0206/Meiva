# meiva:link base/packages/plugins/docs/runtime-contributions.md

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from dis import get_instructions
from functools import wraps
from pathlib import PurePath
from sys import _getframe, monitoring
from threading import RLock, local
from types import CodeType, ModuleType
from typing import TypeGuard

from base.host.boundary.untyped import object_mapping, object_of
from base.packages.plugins.loading import ExternalPreparationUnavailableError

_NATIVE = (
    "agent.graph",
    "agent.runtime.native",
    "agent.state",
    "agent.hooks",
    "agent.checkpoint",
    "base.agents.context.external_attachment.plugin_state_codec",
    "base.agents.context.external_attachment.state_schema",
    "services",
    "langgraph",
)
_IMPORT_ROOTS = frozenset({"agent", "base", "services", "langgraph", "plugins", "meiva_builtins"})
_EVENTS = monitoring.events


def _forbidden(name: str) -> bool:
    return any(name == prefix or name.startswith(prefix + ".") for prefix in _NATIVE) or (
        name.startswith(("plugins.", "meiva_builtins.plugins.")) and name.endswith(".agent_runtime")
    )


@dataclass
class _Scope:
    plugin: str
    attempted: str | None = None

    def check(self, name: str) -> None:
        if _forbidden(name):
            self.attempted = name
            raise ImportError(f"External preparation cannot import {name}")


class _ActiveScope(local):
    current: _Scope | None = None


def _constant_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _forbidden_opcodes(code: CodeType) -> dict[int, str]:
    if not any(
        _forbidden(name) or name in _IMPORT_ROOTS or name == "agent_runtime"
        for name in code.co_names
    ):
        return {}
    instructions = tuple(get_instructions(code))
    blocked: dict[int, str] = {}
    for index, instruction in enumerate(instructions[1:], start=1):
        if instruction.opname != "IMPORT_NAME":
            continue
        module = instruction.argrepr
        if _forbidden(module):
            blocked[instruction.offset] = module
            continue
        fromlist = object_of(getattr, instructions[index - 1], "argval")
        if not _constant_tuple(fromlist):
            continue
        for name in fromlist:
            if name == "agent_runtime" and not module:
                blocked[instruction.offset] = "plugins.relative.agent_runtime"
            elif _forbidden(f"{module}.{name}"):
                blocked[instruction.offset] = f"{module}.{name}"
    return blocked


def _take_monitoring_id() -> int:
    for tool_id in range(6):
        if monitoring.get_tool(tool_id) is None:
            try:
                monitoring.use_tool_id(tool_id, "Meiva External preparation")
            except ValueError:
                continue
            return tool_id
    raise ExternalPreparationUnavailableError("no Python monitoring slot for External preparation")


class ExternalImportBoundary:
    def __init__(self) -> None:
        self.scope = _ActiveScope()
        self.lock = RLock()
        self.depth = 0
        self.tool_id: int | None = None
        self.watched: set[CodeType] = set()
        self.decoded: dict[CodeType, dict[int, str]] = {}

    def enter(self) -> None:
        with self.lock:
            if self.depth == 0:
                tool_id = _take_monitoring_id()
                self.tool_id = tool_id
                _ = monitoring.register_callback(tool_id, _EVENTS.PY_START, self.start)
                _ = monitoring.register_callback(tool_id, _EVENTS.CALL, self.call)
                _ = monitoring.register_callback(tool_id, _EVENTS.INSTRUCTION, self.instruction)
                monitoring.set_events(tool_id, _EVENTS.PY_START | _EVENTS.CALL)
            self.depth += 1

    def leave(self) -> None:
        with self.lock:
            self.depth -= 1
            tool_id = self.tool_id
            if self.depth != 0 or tool_id is None:
                return
            monitoring.set_events(tool_id, 0)
            for code in self.watched:
                monitoring.set_local_events(tool_id, code, 0)
            self.watched.clear()
            for event in (_EVENTS.PY_START, _EVENTS.CALL, _EVENTS.INSTRUCTION):
                _ = monitoring.register_callback(tool_id, event, None)
            monitoring.free_tool_id(tool_id)
            self.tool_id = None

    def start(self, code: CodeType, _offset: int) -> None:
        scope = self.scope.current
        tool_id = self.tool_id
        if scope is None or tool_id is None:
            return
        parts = PurePath(code.co_filename).with_suffix("").parts
        for i, part in enumerate(parts):
            if part in _IMPORT_ROOTS:
                scope.check(".".join(parts[i:]))
        if code not in self.decoded:
            self.decoded[code] = _forbidden_opcodes(code)
        if code not in self.watched and self.decoded[code]:
            with self.lock:
                monitoring.set_local_events(tool_id, code, _EVENTS.INSTRUCTION)
                self.watched.add(code)

    def instruction(self, code: CodeType, offset: int) -> None:
        scope = self.scope.current
        if scope is not None:
            scope.check(self.decoded[code].get(offset, ""))

    def call(self, code: CodeType, _offset: int, fn: object, first: object) -> None:
        scope = self.scope.current
        if scope is None:
            return
        if (
            fn is hasattr
            and isinstance(first, ModuleType)
            and code.co_name == "_handle_fromlist"
            and code.co_filename == "<frozen importlib._bootstrap>"
        ):
            member = object_mapping(_getframe(1).f_locals).get("x")
            if isinstance(member, str):
                scope.check(f"{first.__name__}.{member}")
            return
        if not isinstance(first, str):
            return
        name = object_of(getattr, fn, "__name__", "")
        module = object_of(getattr, fn, "__module__", "")
        if (name, module) not in (("__import__", "builtins"), ("import_module", "importlib")):
            return
        scope.check(first)
        if first == ".agent_runtime" and "plugins" in PurePath(code.co_filename).parts:
            scope.check("plugins.relative.agent_runtime")

    @contextmanager
    def for_plugin(self, plugin: str) -> Generator[None]:
        scope = _Scope(plugin)
        self.enter()
        prior = self.scope.current
        self.scope.current = scope
        try:
            try:
                yield
            finally:
                if scope.attempted is not None:
                    raise ExternalPreparationUnavailableError(
                        f"{scope.plugin}: External preparation attempted to import {scope.attempted}"
                    )
        finally:
            self.scope.current = prior
            self.leave()

    def guard[**P, T](self, plugin: str, call: Callable[P, T]) -> Callable[P, T]:
        @wraps(call)
        def guarded(*args: P.args, **kwargs: P.kwargs) -> T:
            with self.for_plugin(plugin):
                return call(*args, **kwargs)

        return guarded
