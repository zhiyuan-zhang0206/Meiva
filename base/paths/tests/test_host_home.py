# meiva:note
# `host_home`: the shared Python/Rust fixture pins the precedence, tilde and refusal rules.

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypeGuard

import pytest

from base.paths.host_home import host_home

_CASES = (
    Path(__file__).resolve().parents[3]
    / "meiva_meta_harness/host/tests/fixtures/host_home_cases.json"
)


@dataclass(frozen=True, slots=True)
class _Case:
    name: str
    user_home: Path
    environ: dict[str, str]
    expected: Path | None
    error: bool


def _object_of[**P](function: Callable[P, object], /, *args: P.args, **kwargs: P.kwargs) -> object:
    return function(*args, **kwargs)


def _is_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_object_dict(value: object) -> TypeGuard[dict[str, object]]:
    return _is_dict(value) and all(isinstance(key, str) for key in value)


def _is_object_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _load_cases() -> list[_Case]:
    payload = _object_of(json.loads, _CASES.read_text(encoding="utf-8"))
    assert _is_object_dict(payload)
    raw_cases = payload["cases"]
    assert _is_object_list(raw_cases)
    cases: list[_Case] = []
    for raw_case in raw_cases:
        assert _is_object_dict(raw_case)
        name = raw_case["name"]
        user_home = raw_case["user_home"]
        raw_environ = raw_case["environ"]
        assert isinstance(name, str) and isinstance(user_home, str) and _is_object_dict(raw_environ)
        environ = {key: str(value) for key, value in raw_environ.items()}
        raw_expected = raw_case.get("expected")
        expected = Path(raw_expected) if isinstance(raw_expected, str) else None
        cases.append(
            _Case(
                name=name,
                user_home=Path(user_home),
                environ=environ,
                expected=expected,
                error=raw_case.get("error") is True,
            )
        )
    return cases


_ALL_CASES = _load_cases()


@pytest.mark.parametrize("case", _ALL_CASES, ids=[case.name for case in _ALL_CASES])
def test_host_home_matches_the_shared_cases(case: _Case) -> None:
    if case.error:
        with pytest.raises(ValueError):
            _ = host_home(case.environ, user_home=case.user_home)
    else:
        assert host_home(case.environ, user_home=case.user_home) == case.expected
