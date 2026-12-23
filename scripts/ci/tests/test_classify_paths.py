import pytest

from scripts.ci.pull_requests.classify_paths import classify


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
