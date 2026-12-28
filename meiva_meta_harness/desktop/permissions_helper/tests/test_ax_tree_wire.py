from __future__ import annotations

from meiva_meta_harness.desktop.permissions_helper.tests.support import helper_source
from meiva_meta_harness.desktop.permissions_helper.tests.test_permissions_helper import (
    HelperStarter,
)
from meiva_meta_harness.desktop.permissions_helper.tests.test_permissions_helper import (
    fake_helper as fake_helper,
)
from meiva_meta_harness.host.permissions_helper.client import PermissionsHelperClient

_AX = helper_source("Accessibility.swift")
_SERVER = helper_source("Server.swift")


def _recording_client(
    start_server: HelperStarter,
) -> tuple[PermissionsHelperClient, list[tuple[str, dict[str, object]]]]:
    seen: list[tuple[str, dict[str, object]]] = []

    def handler(req: dict[str, object]) -> dict[str, object]:
        args = {key: value for key, value in req.items() if key != "method"}
        seen.append((str(req["method"]), args))
        return {"id": req["id"], "ok": True, "result": {}}

    return PermissionsHelperClient(start_server(handler)), seen


def test_ax_tree_request_carries_the_bounds_and_omits_an_absent_scope(
    fake_helper: HelperStarter,
) -> None:
    helper, seen = _recording_client(fake_helper)
    helper.ax_tree("Finder")
    method, args = seen[0]
    assert method == "ax_tree"
    assert args["app"] == "Finder"
    assert (args["max_nodes"], args["max_depth"], args["budget_ms"], args["timeout_ms"]) == (
        600,
        14,
        1500,
        400,
    )
    assert "scope" not in args
    assert args["enable_ax"] is True


def test_swift_walk_is_bounded_and_never_echoes_secure_fields() -> None:
    walk = _AX.split("func axTree(", 1)[1].split("func axAct(", 1)[0]
    assert "AXUIElementSetMessagingTimeout" in walk
    assert "timeIntervalSince(started) > budget" in walk
    assert "nodes.count >= maxNodes" in walk
    assert "depth + 1 >= maxDepth" in walk
    assert 'node["subrole"] as? String != "AXSecureTextField"' in walk


def test_swift_ax_act_gates_validates_and_never_echoes_the_value() -> None:
    gated = _SERVER.split("let axGatedMethods: Set<String> = [", 1)[1].split("]", 1)[0]
    assert '"ax_act"' in gated
    assert 'case "ax_act": result = try axAct(req)' in _SERVER
    assert '"ax_act_v1": true' in _SERVER
    act = _AX.split("func axAct(", 1)[1]
    assert "axSignature(role: role, values: values) == entry.sig" in act
    assert "AXUIElementIsAttributeSettable" in act
    assert "AXUIElementSetMessagingTimeout" in act
    assert 'result["value"]' not in act and "\\(text)" not in act
