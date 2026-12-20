from pathlib import Path

import pytest

from scripts.ci.pull_requests.classify_paths import classify, one_hop_python


def test_python_selection_stops_at_direct_imports_and_immediate_directories(tmp_path: Path) -> None:
    tests = {
        "pkg/tests/test_adjacent.py": "",
        "pkg/tests/deep/test_distant.py": "",
        "other/tests/test_direct.py": "from pkg import edited\n",
        "pkg/tests/deep/test_relative.py": "from ...edited import value\n",
        "far/tests/test_transitive.py": "import pkg.facade\n",
        "other/tests/test_edited.py": "",
        "pkg/side/tests/test_deleted.py": "",
    }
    for path, source in tests.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source)
    (tmp_path / "pkg/side/tests/test_deleted.py").unlink()
    changed = ["pkg/edited.py", "other/tests/test_edited.py", "pkg/side/removed.py"]
    selected = one_hop_python(tmp_path, changed, list(tests))
    assert selected == [
        "other/tests/test_direct.py",
        "other/tests/test_edited.py",
        "pkg/tests/deep/test_relative.py",
        "pkg/tests/test_adjacent.py",
    ]


def test_scope_keeps_ordinary_code_and_docs_off_the_broad_gate() -> None:
    assert classify(["docs/conventions/testing.md"]) == (False, False, False)
    assert classify(["meiva_meta_harness/host/docs/runtime_interpreter.md"]) == (
        False,
        False,
        False,
    )
    assert classify(["ui/web/src/timeline.ts"]) == (True, False, False)
    assert classify(["meiva/shell/background.py"]) == (False, True, False)
    assert classify(["meiva_meta_harness/storage/schemas/agent.py"]) == (False, True, True)
    assert classify(["ui/web/src/lib/transport/host/live.ts"]) == (True, True, True)
    assert classify([".github/workflows/ci.yml"]) == (False, True, True)
    assert classify(["scripts/structure/platform_lane_coverage.py"]) == (False, True, True)


def test_removed_high_risk_paths_no_longer_force_the_broad_gate() -> None:
    for retired in (
        "base/toolchain/migrations/0001.py",
        "migrations/0001.sql",
        "gateway/routes.py",
        "scripts/structure/platform_lane.py",
    ):
        assert classify([retired])[2] is False, retired
    assert classify(["tests/integration/browser_http/fixtures/fixture.py"]) == (False, True, True)


@pytest.mark.parametrize(
    "path",
    [
        "meiva_harness/process.py",
        "meiva_harness/record_wire.py",
        "meiva_harness/tests/test_protocol.py",
        "meiva_meta_harness/agent_host/invocation/external/meiva_harness.py",
        "meiva_meta_harness/harness/codex/transport.py",
        "meiva_meta_harness/entrypoints/node_entry.py",
    ],
)
def test_harness_contract_and_process_changes_keep_the_broad_gate(path: str) -> None:
    assert classify([path]) == (False, True, True)


def test_ordinary_harness_implementation_keeps_the_fast_lane() -> None:
    assert classify(["meiva_harness/lm/usage/pricing.py"]) == (False, True, False)
