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
from typing import SupportsIndex

from base.host.boundary.untyped import object_of
from base.paths import meiva_home

_LANGCHAIN = ("langchain", "langgraph", "langsmith")


def _langchain_modules() -> list[str]:
    return sorted(name for name in sys.modules if name.startswith(_LANGCHAIN))


def graph_light() -> dict[str, object]:
    import meiva_harness.agent.execution.protocol  # noqa: F401  # pyright: ignore[reportUnusedImport]

    heavy = sorted(
        name
        for name in sys.modules
        if name
        in (
            "meiva_harness.agent.graph._build",
            "meiva_harness.agent.graph.claim.node",
            "meiva_harness.agent.graph.llm.node",
            "meiva_harness.agent.graph.exec.node",
        )
    )
    return {"heavy": heavy, "langchain": len(_langchain_modules())}


def stateless_request() -> dict[str, object]:
    import tempfile

    from meiva_harness.agent.execution.protocol import read_request_deferring_report

    req = Path(tempfile.mkdtemp(prefix="lazy-child-")) / "req-x.json"
    req.write_text(
        json.dumps(
            {
                "v": 2,
                "code": "pass",
                "agent_id": None,
                "context": {
                    "identity": {
                        "agent_id": None,
                        "owns_loop": True,
                        "actor": None,
                        "workspace": None,
                    },
                },
                "timeout_s": 1.0,
                "launch": {"machine": "probe-node", "settings": {}},
            }
        ),
        encoding="utf-8",
    )
    payload, _ = read_request_deferring_report(req)
    serde = sorted(
        name
        for name in sys.modules
        if name in ("langgraph.checkpoint.serde.jsonplus", "meiva_harness.agent.state")
    )
    return {"state": payload.state, "loaded": serde}


def process_boot_import() -> dict[str, object]:
    import meiva_harness.agent.process_boot  # noqa: F401  # pyright: ignore[reportUnusedImport]

    loaded = sorted(
        name
        for name in sys.modules
        if name in ("meiva_harness.lm.factory", "langchain_core.language_models.chat_models")
    )
    return {"loaded": loaded, "langchain": len(_langchain_modules())}


def registry_leaf() -> dict[str, object]:
    import base.api_contracts.harness.model.model_catalog  # noqa: F401  # pyright: ignore[reportUnusedImport]

    loaded = sorted(
        name
        for name in sys.modules
        if name in ("meiva_harness.lm.factory", "meiva_harness.lm.provider_api")
        or name.startswith(_LANGCHAIN)
    )
    return {"loaded": loaded}


def provider_registration_surface() -> dict[str, object]:
    import meiva_harness.lm.provider_api  # noqa: F401  # pyright: ignore[reportUnusedImport]

    return {"heavy": _langchain_modules()}


def provider_plugin_load() -> dict[str, object]:
    from meiva_harness.lm.providers.registry import build_model_catalog

    catalog = build_model_catalog(home=meiva_home())
    return {"bindings": len(catalog.bindings), "heavy": _langchain_modules()}


def graph_reexports() -> dict[str, object]:
    import meiva_harness.agent.graph as graph_package

    functions = [
        graph_package.build_graph,
        graph_package.claim_node,
        graph_package.exec_node,
        graph_package.llm_node,
    ]
    return {
        "identity": graph_package.build_graph.__module__ == "meiva_harness.agent.graph._build",
        "callable": all(callable(fn) for fn in functions),
    }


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


def stateful_request_raw(req: str) -> dict[str, object]:
    from meiva_harness.agent.execution.protocol import read_request_deferring_report

    payload, _ = read_request_deferring_report(Path(req))
    return {
        "state": payload.state,
        "raw": payload.state_raw is not None,
        "agent_state": "meiva_harness.agent.state" in sys.modules,
        "heavy": _langchain_modules(),
    }


def _snapshot(tag: str) -> dict[str, object]:
    from meiva.sdk_surface import process_context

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


class _ImportingModuleName(str):
    """A `sys.modules` key that imports something when the snapshot filters it."""

    def startswith(
        self,
        prefix: str | tuple[str, ...],
        start: SupportsIndex | None = None,
        end: SupportsIndex | None = None,
    ) -> bool:
        sys.modules["lazy_child_snapshot_added"] = None  # pyright: ignore[reportArgumentType]
        return super().startswith(prefix, start, end)


def child_state_lazy(req: str, mutate_module_names: str) -> dict[str, object]:
    import meiva
    from meiva_harness.agent.execution import child as exec_child
    from meiva_harness.agent.execution.protocol import read_request_deferring_report

    child = exec_child.import_runtime(0.0)  # the child boot's step that binds the SDK
    payload, _ = read_request_deferring_report(Path(req))
    meiva.ensure_sdk_surface_installed()
    boot = _snapshot("boot")
    exec_child.build_state_slot(child, payload)
    if mutate_module_names == "mutate":
        # Force an import-table change during filtering, without timing or retries.
        sys.modules[_ImportingModuleName("lazy_child_snapshot_trigger")] = None  # pyright: ignore[reportArgumentType]
        armed = _snapshot("armed")
        assert "lazy_child_snapshot_added" in sys.modules
        del sys.modules["lazy_child_snapshot_trigger"]
        del sys.modules["lazy_child_snapshot_added"]
    else:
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
    "graph_light": graph_light,
    "stateless_request": stateless_request,
    "process_boot_import": process_boot_import,
    "registry_leaf": registry_leaf,
    "provider_registration_surface": provider_registration_surface,
    "provider_plugin_load": provider_plugin_load,
    "graph_reexports": graph_reexports,
    "plugin_surface_load": plugin_surface_load,
    "stateful_request_raw": stateful_request_raw,
    "child_state_lazy": child_state_lazy,
    "child_cwd_set_first_touch": child_cwd_set_first_touch,
}

if __name__ == "__main__":
    sys.stdout.write(json.dumps(PROBES[sys.argv[1]](*sys.argv[2:])) + "\n")
