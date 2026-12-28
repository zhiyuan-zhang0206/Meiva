from __future__ import annotations

from pathlib import Path

from scripts.structure import service_units


def test_service_discovery_lists_host_services(tmp_path: Path) -> None:
    for path in (
        "mmhr/desktop/browser/daemon.py",
        "mmhr/desktop/docs/browser.md",
        "mmhr/desktop/tests/test_x.py",
        "mmhr/external_bridge/cli.py",
        "mmhr/derived/memory_indexer/daemon.py",
        "meiva_harness/agent/execution/child.py",
    ):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("")
    assert service_units.build(tmp_path) == {
        "mmhr.desktop.browser",
        "mmhr.external_bridge",
        "mmhr.derived.memory_indexer",
    }
