# meiva:note
# `meiva/sdk_surface/pure/plans/call_counting/surface_plan.py` unit tests: how the namespace walk
# tells members apart and the name an MCP call is counted under. The installed recorders are
# covered by `meiva/tests/test_call_counting.py`.

from __future__ import annotations

from types import ModuleType, SimpleNamespace

from meiva.sdk_surface.pure.plans.call_counting.surface_plan import (
    MemberKind,
    mcp_call_name,
    member_kind,
)


def _routine() -> None: ...


def test_the_walk_wraps_routines_descends_into_namespaces_and_skips_the_rest() -> None:
    assert member_kind(_routine) is MemberKind.ROUTINE
    assert member_kind(len) is MemberKind.ROUTINE
    assert member_kind(ModuleType("m")) is MemberKind.NAMESPACE
    assert member_kind(SimpleNamespace()) is MemberKind.NAMESPACE
    assert member_kind(SimpleNamespace) is MemberKind.OTHER
    assert member_kind(3) is MemberKind.OTHER
    assert member_kind(None) is MemberKind.OTHER


def test_an_mcp_call_is_counted_under_its_runtime_server_and_tool() -> None:
    assert mcp_call_name("exa", "search") == "mcps.exa.search"
