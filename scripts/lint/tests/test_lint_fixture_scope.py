from __future__ import annotations

from pathlib import Path

import pytest

from scripts.lint import fixture_scope as _lint


def _findings(src: str, rel: str = "tests/sub/conftest.py", *, init: bool = False) -> list[str]:
    return [msg for _, msg in _lint.findings_in_source(src, rel, has_package_init=init)]


def test_session_scoped_env_write_in_a_subdirectory_conftest_is_flagged() -> None:
    src = (
        '@pytest.fixture(scope="session", autouse=True)\n'
        "def _process_env():\n"
        '    prev = os.environ.get("MEIVA_HOME")\n'
        '    os.environ["MEIVA_HOME"] = "/tmp/x"\n'
        "    try:\n"
        "        yield\n"
        "    finally:\n"
        '        os.environ["MEIVA_HOME"] = prev\n'
    )
    found = _findings(src)
    assert len(found) == 1
    assert "os.environ['MEIVA_HOME']" in found[0]


def test_a_function_scoped_fixture_may_mutate_the_environment() -> None:
    src = (
        "@pytest.fixture\n"
        "def scenario_env():\n"
        '    prev = os.environ.get("MEIVA_LLM_OVERRIDE")\n'
        '    os.environ["MEIVA_LLM_OVERRIDE"] = "x"\n'
        "    try:\n"
        "        yield\n"
        "    finally:\n"
        '        os.environ["MEIVA_LLM_OVERRIDE"] = prev\n'
    )
    assert _findings(src) == []


_PROVISIONED_DB = (
    '@pytest.fixture(scope="session", autouse=True)\n'
    "def provisioned_db():\n"
    "    with postgres() as url:\n"
    '        os.environ["MEIVA_DB_URL"] = url\n'
    "        yield url\n"
)


def test_the_provisioning_plugins_session_fixtures_are_not_flagged() -> None:
    assert (
        _lint.findings_in_source(
            _PROVISIONED_DB, "tests/fixtures/provisioning.py", has_package_init=False
        )
        == []
    )


_PACKAGE_FIXTURE = '@pytest.fixture(scope="package")\ndef _pkg():\n    yield\n'


def test_package_scope_without_an_init_py_is_flagged() -> None:
    found = _findings(_PACKAGE_FIXTURE, init=False)
    assert len(found) == 1
    assert "tests/sub/__init__.py does not exist" in found[0]


def test_package_scope_with_an_init_py_is_not_flagged() -> None:
    assert _findings(_PACKAGE_FIXTURE, init=True) == []


def test_a_non_literal_scope_is_reported() -> None:
    src = "@pytest.fixture(scope=_SCOPE)\ndef _dyn():\n    yield\n"
    assert "non-literal `scope=`" in _findings(src)[0]


def test_setup_env_keys_ignores_the_teardown_restore_loop() -> None:
    src = (
        '@pytest.fixture(scope="package")\n'
        "def _env():\n"
        "    prev = {k: os.environ.get(k) for k in _env_keys}\n"
        '    os.environ["MEIVA_HOME"] = "/tmp/x"\n'
        "    try:\n"
        "        yield\n"
        "    finally:\n"
        "        for k, v in prev.items():\n"
        "            os.environ[k] = v\n"
    )
    literal, dynamic = _lint.setup_env_keys(src, "_env")
    assert literal == frozenset({"MEIVA_HOME"})
    assert dynamic == frozenset()


def test_setup_env_keys_reports_a_computed_setup_key_as_dynamic() -> None:
    src = (
        '@pytest.fixture(scope="package")\n'
        "def _env():\n"
        '    os.environ[f"MEIVA_{name.upper()}"] = "1"\n'
        "    yield\n"
    )
    literal, dynamic = _lint.setup_env_keys(src, "_env")
    assert literal == frozenset()
    assert dynamic == frozenset({"f'MEIVA_{name.upper()}'"})


def test_setup_env_keys_covers_pop_as_well_as_assignment() -> None:
    src = (
        '@pytest.fixture(scope="package")\n'
        "def _env():\n"
        '    os.environ["A"] = "1"\n'
        '    os.environ.pop("B", None)\n'
        '    del os.environ["C"]\n'
        "    yield\n"
    )
    literal, _ = _lint.setup_env_keys(src, "_env")
    assert literal == frozenset({"A", "B", "C"})


def test_explicit_missing_target_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = tmp_path / "conftest.py"
    good.write_text("value = 1\n", encoding="utf-8")
    missing = tmp_path / "typo.py"
    assert _lint.main([str(missing)]) == 1
    assert str(missing) in capsys.readouterr().err
    assert _lint.main([str(good), str(missing)]) == 1


def test_configured_new_host_joins_the_default_fixture_scan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["new_component/**/tests"]\n', encoding="utf-8"
    )
    fixture = tmp_path / "new_component/nested/tests/conftest.py"
    fixture.parent.mkdir(parents=True)
    fixture.write_text(
        'import os\nimport pytest\n@pytest.fixture(scope="session")\n'
        'def leaky():\n    os.environ["MEIVA_SCOPE_PROOF"] = "1"\n',
        encoding="utf-8",
    )
    assert _lint.main([], repo_root=tmp_path) == 1
    assert "new_component/nested/tests/conftest.py" in capsys.readouterr().out
    assert _lint.main(["--only", "pyproject.toml"], repo_root=tmp_path) == 1
    assert "new_component/nested/tests/conftest.py" in capsys.readouterr().out


@pytest.mark.parametrize(
    "testpaths",
    [
        "[]",
    ],
)
def test_fixture_scan_rejects_invalid_test_scope_configuration(
    tmp_path: Path, testpaths: str
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        f"[tool.pytest.ini_options]\ntestpaths = {testpaths}\n", encoding="utf-8"
    )
    with pytest.raises((ValueError, TypeError), match="pytest testpaths"):
        _lint.main([], repo_root=tmp_path)
