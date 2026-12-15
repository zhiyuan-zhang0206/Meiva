from __future__ import annotations

from pathlib import Path

from scripts.lint import fixture_scope as _lint

_REPO_ROOT = Path(__file__).resolve().parents[2]


_E2E_CONFTEST = _REPO_ROOT / "tests" / "e2e" / "conftest.py"


def test_the_real_e2e_conftest_is_flagged_if_the_package_init_is_deleted() -> None:
    src = _E2E_CONFTEST.read_text(encoding="utf-8")
    found = _lint.findings_in_source(src, "tests/e2e/conftest.py", has_package_init=False)
    messages = [m for _, m in found]
    assert any("tests/e2e/__init__.py does not exist" in m for m in messages)
    for fixture_name in ("playwright_runtime", "playwright_browser"):
        assert any(
            fixture_name in m and "tests/e2e/__init__.py does not exist" in m for m in messages
        )
    assert _lint.findings_in_source(src, "tests/e2e/conftest.py", has_package_init=True) == []
