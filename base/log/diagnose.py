# meiva:note
# No sink in this process renders a traceback frame's local variables.
#
# loguru's `diagnose` defaults to True: on a record that carries an exception it inlines the value of
# every local variable of every frame in the traceback, next to the source line that used it.
# `add_sink` opens every sink this repository creates with `diagnose=False`, but the sinks we open are
# not the only ones a process has. loguru creates its own default stderr handler at `import loguru`,
# before any of our code runs, and every process that never calls `prepare_process_logging()` keeps
# it: the MCP daemon that opens its own sink, the pty session server, and any script
# that imports the SDK. That handler writes to whatever stderr is, which for a supervised unit is
# the launchd job's stderr file.
#
# `base.log.redaction` masks a value by the name of the structured field that carries it. `diagnose`
# renders values under names nothing can interpret -- a password held in a variable called `x`
# matches no rule -- so the quantity has to close too: not "mostly masked", but "no handler renders
# frame variables at all".
#
# It is installed through `base.log.sinks.guard_default_logging` at both kinds of seams: `add_sink`
# disables frame-variable rendering on every handler registered before the sink it is opening, and
# the SDK, call-policy and bootstrap entry points run the same guard for tool subprocesses (`python
# -c "import meiva; ..."`) that never call `prepare_process_logging()` or `add_sink()` and therefore
# log straight to loguru's default stderr handler 0. Importing `base.log` stays free of
# side effects so embedded callers keep their own logging untouched until a Meiva entry runs.
#
# The remaining way in is a `logger.add` called directly, which no runtime hook sees before the record
# is already formatted. That one is refused in source instead:
# `base/log/tests/test_lint_sink_placement.py` allows only the one in `base.log.sinks.add_sink`.
#
# loguru exposes no accessor for the registry or for a handler's flag, so both are read through its
# private attributes and validated there; a guard that cannot see what it is guarding raises instead
# of reporting a safety nobody checked.

from __future__ import annotations

from collections.abc import Callable, Mapping
from importlib.metadata import version
from typing import TypeGuard

from loguru import logger
from loguru._handler import Handler

__all__ = ["diagnosing_handler_ids", "disable_frame_variable_rendering"]


def _object_of[**P](function: Callable[P, object], /, *args: P.args, **kwargs: P.kwargs) -> object:
    return function(*args, **kwargs)


def _is_mapping(value: object) -> TypeGuard[Mapping[object, object]]:
    return isinstance(value, Mapping)


def _handler_items() -> list[tuple[int, Handler]]:
    core = _object_of(getattr, logger, "_core", None)
    registry = _object_of(getattr, core, "handlers", None)
    if not _is_mapping(registry):
        raise RuntimeError(
            f"loguru {version('loguru')} no longer exposes its handler registry where "
            "base.log.diagnose reads it: update this module to the new location before any process "
            "claims its sinks do not render frame variables"
        )
    items: list[tuple[int, Handler]] = []
    for raw_id, handler in list(registry.items()):
        if (
            not isinstance(raw_id, int)
            or isinstance(raw_id, bool)
            or not isinstance(handler, Handler)
        ):
            raise TypeError(
                f"loguru {version('loguru')} handler registry entry has unexpected type "
                f"({type(raw_id).__name__}, {type(handler).__name__}): update base.log.diagnose"
            )
        items.append((raw_id, handler))
    return items


def _formatter(handler: Handler) -> object:
    formatter = _object_of(getattr, handler, "_exception_formatter", None)
    if formatter is None:
        raise RuntimeError(
            f"a loguru {version('loguru')} handler has no exception formatter: base.log.diagnose "
            "cannot tell whether this sink renders frame variables, and a sink nobody can inspect "
            "must not be reported as safe"
        )
    return formatter


def _diagnose_of(formatter: object) -> bool:
    diagnose = _object_of(getattr, formatter, "_diagnose", None)
    if diagnose is None:
        raise RuntimeError(
            f"loguru {version('loguru')} no longer exposes a handler's `diagnose` flag where "
            "base.log.diagnose reads it: update this module to the new location before any process "
            "claims its sinks do not render frame variables"
        )
    if not isinstance(diagnose, bool):
        raise TypeError(
            f"loguru {version('loguru')} handler `diagnose` flag has unexpected type "
            f"{type(diagnose).__name__}: expected bool"
        )
    return diagnose


# meiva:note
# The invariant read as a set of ids rather than a predicate, so a failure names the unsafe sinks
# instead of saying one exists.
def diagnosing_handler_ids() -> list[int]:
    return [
        handler_id for handler_id, handler in _handler_items() if _diagnose_of(_formatter(handler))
    ]


# meiva:note
# Idempotent, and it changes the handler in place rather than removing and re-adding it: a process
# that calls this before opening a sink keeps its stderr output, it just no longer carries the state
# of the failing frames.
def disable_frame_variable_rendering() -> list[int]:
    changed: list[int] = []
    for handler_id, handler in _handler_items():
        formatter = _formatter(handler)
        if _diagnose_of(formatter):
            # meiva:note
            # The flag belongs to a third-party object with no setter of its own. Writing it is the
            # whole point of this module, and the handler keeps every other setting it was registered
            # with -- format, level, filter and the colorize decision its owner configured.
            setattr(formatter, "_diagnose", False)  # noqa: B010
            changed.append(handler_id)
    return changed
