# meiva:note
# What the call-counting recorder decides over values it read: how the namespace walk treats a
# member it found and the name an MCP tool call is counted under. The shell (`call_counting.py`)
# walks the live namespace and reads the bound context; these functions only choose.
# meiva:link meiva/docs/sdk-surface/sdk-surface.md

from __future__ import annotations

import inspect
from enum import Enum, auto
from types import ModuleType, SimpleNamespace


class MemberKind(Enum):
    ROUTINE = auto()
    NAMESPACE = auto()
    OTHER = auto()


# meiva:note
# How the namespace walk treats a member it found without evaluating it: a routine is a counting
# target, a module or plain namespace is walked into, anything else (a class, a constant) is
# skipped.
def member_kind(member: object) -> MemberKind:
    if inspect.isroutine(member):
        return MemberKind.ROUTINE
    if isinstance(member, (ModuleType, SimpleNamespace)):
        return MemberKind.NAMESPACE
    return MemberKind.OTHER


# meiva:note
# The name an MCP tool call is counted under: the runtime server and tool, because the dynamic
# MCP surface cannot be walked.
def mcp_call_name(server: str, tool: str) -> str:
    return f"mcps.{server}.{tool}"
