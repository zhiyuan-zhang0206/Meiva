import pytest

from scripts.ci.pull_requests.classify_paths import classify, classify_rust


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("docs/conventions/testing.md", (False, False)),
        ("ui/web/src/timeline.ts", (True, False)),
        ("ui/web/src/lib/transport/host/live.ts", (True, True)),
        ("ui/web/openapi.json", (True, True)),
        ("tests/integration/browser_http/fixtures/page.md", (False, True)),
        ("meiva/shell/background.py", (False, True)),
        (".github/workflows/ci.yml", (True, True)),
        (".github/actions/meizel/action.yml", (True, True)),
        ("scripts/ci/test_cache_evidence.py", (True, True)),
        ("scripts/ci/test_cache_shadow.py", (True, True)),
        ("scripts/ci/pull_requests/classify_paths.py", (True, True)),
        ("scripts/ci/shard_counts.py", (False, True)),
    ],
)
def test_classify_selects_the_suites_that_consume_each_path(
    path: str, expected: tuple[bool, bool]
) -> None:
    assert classify([path]) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("mmhr/desktop/rust_bridge/src/main.rs", True),
        ("mmhr/cli/rust_client/Cargo.toml", True),
        ("mmhr/host_root/rust_supervisor/parity_check.py", True),
        (".github/workflows/ci.yml", True),
        ("scripts/ci/pull_requests/classify_paths.py", True),
        ("scripts/ci/rust_bridge_parity_check.py", True),
        ("docs/conventions/testing.md", False),
        ("ui/web/src/timeline.ts", False),
        ("meiva/shell/background.py", False),
    ],
)
def test_classify_rust_matches_only_rust_crates_and_rust_ci_inputs(
    path: str, expected: bool
) -> None:
    assert classify_rust([path]) is expected
