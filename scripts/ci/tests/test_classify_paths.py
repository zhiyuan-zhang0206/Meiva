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
        (".github/workflows/ci.yml", (False, True)),
    ],
)
def test_only_documents_and_frontend_changes_skip_the_backend(
    path: str, expected: tuple[bool, bool]
) -> None:
    assert classify([path]) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("meiva_meta_harness/desktop/rust_bridge/src/main.rs", True),
        ("meiva_meta_harness/cli/rust_client/Cargo.toml", True),
        ("meiva_meta_harness/host_root/rust_supervisor/parity_check.py", True),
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
