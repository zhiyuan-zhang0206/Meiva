from __future__ import annotations

from pathlib import Path

import pytest

from scripts.lint.diagnostics import loguru_format as _lint


def _lines(src: str) -> list[int]:
    return [lineno for lineno, _ in _lint.violations_in_source(src)]


def test_printf_placeholder_on_base_log_logger_is_flagged() -> None:
    src = 'from base.log import logger\nlogger.warning("gate for %s raised: %s", name, exc)\n'
    violations = _lint.violations_in_source(src)
    assert [lineno for lineno, _ in violations] == [2]
    assert "'%s'" in violations[0][1]


def test_positional_args_without_any_field_are_flagged() -> None:
    src = 'from base.log import logger\nlogger.info("done", count)\n'
    violations = _lint.violations_in_source(src)
    assert len(violations) == 1
    assert "no `{}` field" in violations[0][1]


@pytest.mark.parametrize(
    "src",
    [
        'from base.log import logger\nlogger.warning("gate for {} raised: {}", name, exc)\n',
    ],
)
def test_correct_or_unverifiable_calls_are_clean(src: str) -> None:
    assert _lines(src) == []


def test_exemption_marker_on_any_line_of_the_call() -> None:
    src = (
        "from base.log import logger\n"
        "logger.info(\n"
        '    "literal %s",  # log-format-ok: proves the drop\n'
        "    x,\n"
        ")\n"
    )
    assert _lines(src) == []


def test_explicit_missing_target_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = tmp_path / "ok.py"
    good.write_text("value = 1\n", encoding="utf-8")
    missing = tmp_path / "typo.py"
    assert _lint.main([str(missing)]) == 1
    assert str(missing) in capsys.readouterr().err
    assert _lint.main([str(good), str(missing)]) == 1


def test_explicit_directory_target_is_scanned(tmp_path: Path) -> None:
    (tmp_path / "ok.py").write_text("value = 1\n", encoding="utf-8")
    assert _lint.main([str(tmp_path)]) == 0
    (tmp_path / "bad.py").write_text(
        'from base.log import logger\nlogger.info("x %s", x)\n', encoding="utf-8"
    )
    assert _lint.main([str(tmp_path)]) == 1


@pytest.mark.parametrize(
    "src",
    [
        'import logging\n_log = logging.getLogger("svc")\n_log.info("n={}", n)\n',
    ],
)
def test_loguru_style_fields_on_a_stdlib_logger_are_flagged(src: str) -> None:
    violations = _lint.violations_in_source(src)
    assert len(violations) == 1
    assert "stdlib logging call" in violations[0][1]
    assert "%s" in violations[0][1]


@pytest.mark.parametrize(
    "src",
    [
        'import logging\n_log = logging.getLogger("a")\n_log.info("n=%s", n)\n',
    ],
)
def test_correct_or_unverifiable_stdlib_calls_are_clean(src: str) -> None:
    assert _lines(src) == []


def test_a_module_with_both_loggers_is_judged_per_variable() -> None:
    src = (
        "import logging\n"
        "from base.log import logger\n"
        '_log = logging.getLogger("svc")\n'
        'logger.info("a={}", a)\n'
        '_log.info("a=%s", a)\n'
        '_log.info("a={}", a)\n'
        'logger.info("a=%s", a)\n'
    )
    violations = _lint.violations_in_source(src)
    assert [lineno for lineno, _ in violations] == [6, 7]
    assert "stdlib logging call" in violations[0][1]
    assert "loguru call" in violations[1][1]


@pytest.mark.parametrize(
    "src",
    [
        'from base.log import logger\nlogger.warning("gate raised", exc_info=True)\n',
    ],
)
def test_exc_info_on_a_loguru_call_is_flagged(src: str) -> None:
    violations = _lint.violations_in_source(src)
    assert len(violations) == 1
    assert "exc_info" in violations[0][1]
    assert "opt(exception=True)" in violations[0][1]


@pytest.mark.parametrize(
    "src",
    [
        'import logging\n_log = logging.getLogger("svc")\n_log.warning("failed", exc_info=True)\n',
    ],
)
def test_exc_info_outside_loguru_log_calls_is_clean(src: str) -> None:
    assert _lines(src) == []
