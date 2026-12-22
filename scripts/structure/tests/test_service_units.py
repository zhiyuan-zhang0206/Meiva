from __future__ import annotations

from pathlib import Path

from scripts.structure import placement, service_units


def test_modules_resolve_to_their_service_or_application() -> None:
    assert placement.unit_of("meiva_meta_harness.desktop.browser.tab_groups.grouping") == (
        "meiva_meta_harness.desktop.browser"
    )
    assert placement.unit_of("meiva_meta_harness.external_bridge.cli") == (
        "meiva_meta_harness.external_bridge"
    )
    assert placement.unit_of("meiva_meta_harness.derived.memory_indexer.daemon") == (
        "meiva_meta_harness.derived.memory_indexer"
    )
    assert placement.unit_of("meiva_harness.agent.execution.child") == "meiva_harness"
    assert placement.unit_of("base.daemon.pidfile") == "base"


def test_service_discovery_lists_host_services(tmp_path: Path) -> None:
    for path in (
        "meiva_meta_harness/desktop/browser/daemon.py",
        "meiva_meta_harness/desktop/docs/browser.md",
        "meiva_meta_harness/desktop/tests/test_x.py",
        "meiva_meta_harness/external_bridge/cli.py",
        "meiva_meta_harness/derived/memory_indexer/daemon.py",
        "meiva_harness/agent/execution/child.py",
    ):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("")
    assert service_units.build(tmp_path) == {
        "meiva_meta_harness.desktop.browser",
        "meiva_meta_harness.external_bridge",
        "meiva_meta_harness.derived.memory_indexer",
    }
