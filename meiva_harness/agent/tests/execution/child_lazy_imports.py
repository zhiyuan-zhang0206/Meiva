"""Probes of what the exec child's start path leaves in `sys.modules`; run by test_lazy_child_imports.

`python -I -B -X utf8 child_lazy_imports.py <probe> [<argument> ...]` imports what one scenario
imports, in a fresh interpreter, and prints one JSON report on its last line. Every probe imports
inside its own function: a module-level import would change what the probe measures.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path

from base.host.boundary.untyped import object_of

_LANGCHAIN = ("langchain", "langgraph", "langsmith")


def _langchain_modules() -> list[str]:
    return sorted(name for name in sys.modules if name.startswith(_LANGCHAIN))


_PLUGIN_ROOTS = ("meiva_harness.features.",)


def _plugin_modules(suffix: str) -> list[str]:
    return sorted(
        name for name in sys.modules if name.endswith(suffix) and name.startswith(_PLUGIN_ROOTS)
    )


def plugin_surface_load() -> dict[str, object]:
    import meiva
    from meiva_harness.agent.execution.child import builtin_exec_surface

    assert builtin_exec_surface(), "the exec surface declared nothing"
    meiva.ensure_sdk_surface_installed()
    agent_side = sorted(
        name
        for name in sys.modules
        if name == "meiva_harness.agent.state"
        or name.startswith(("meiva_harness.agent.graph", "meiva_harness.agent.hooks"))
    )
    return {
        "agent_side": agent_side,
        "heavy": _langchain_modules(),
        "faces": _plugin_modules(".agent_runtime"),
        "surfaces": _plugin_modules(".surface"),
    }


def _snapshot(tag: str) -> dict[str, object]:
    from meiva.sdk_surface.context.process import process_context

    # Child imports may continue while the report is filtered. Observe one table.
    modules = sys.modules.copy()
    return {
        "tag": tag,
        "state_is_none": not process_context.in_exec_turn(),
        "agent_state": "meiva_harness.agent.state" in modules,
        "faces": any(
            name.endswith(".agent_runtime") and name.startswith(_PLUGIN_ROOTS) for name in modules
        ),
        "heavy": sorted(name for name in modules if name.startswith(_LANGCHAIN)),
    }


def child_state_lazy(req: str) -> dict[str, object]:
    import meiva
    from meiva_harness.agent.execution import child as exec_child
    from meiva_harness.agent.execution.protocol import read_request_deferring_report

    child = exec_child.import_runtime(0.0)  # the child boot's step that binds the SDK
    payload, _ = read_request_deferring_report(Path(req))
    meiva.ensure_sdk_surface_installed()
    boot = _snapshot("boot")
    exec_child.build_state_slot(child, payload)
    armed = _snapshot("armed")
    object_of(getattr, child.meiva.state, "halted")
    return {"boot": boot, "armed": armed, "touched": _snapshot("touched")}


def child_cwd_set_first_touch(req: str, arg: str) -> dict[str, object]:
    import meiva
    from meiva_harness.agent.execution import child as exec_child
    from meiva_harness.agent.execution.protocol import read_request_deferring_report

    child = exec_child.import_runtime(0.0)  # the child boot's step that binds the SDK
    payload, _ = read_request_deferring_report(Path(req))
    meiva.ensure_sdk_surface_installed()
    exec_child.build_state_slot(child, payload)

    out: dict[str, object] = {}
    try:
        meiva.cwd.set(arg)  # the very first state touch — no warm-up read
        out["set"] = "ok"
    except Exception as e:  # the report carries the failure (type + message)
        out["set"] = f"{type(e).__name__}: {e}"
    out["state_update_keys"] = sorted(meiva.state_update)
    out["cwd_after"] = str(meiva.cwd.get())
    return out


PROBES: dict[str, Callable[..., dict[str, object]]] = {
    "plugin_surface_load": plugin_surface_load,
    "child_state_lazy": child_state_lazy,
    "child_cwd_set_first_touch": child_cwd_set_first_touch,
}

if __name__ == "__main__":
    sys.stdout.write(json.dumps(PROBES[sys.argv[1]](*sys.argv[2:])) + "\n")
