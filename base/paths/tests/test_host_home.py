# meiva:note
# `host_home`: the shared Python/Rust fixture pins the precedence, tilde and refusal rules.

from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.paths.host_home import host_home

_CASES = (
    Path(__file__).resolve().parents[3]
    / "meiva_meta_harness/host/tests/fixtures/host_home_cases.json"
)


@pytest.mark.parametrize(
    "case",
    json.loads(_CASES.read_text(encoding="utf-8"))["cases"],
    ids=lambda case: str(case["name"]),
)
def test_host_home_matches_the_shared_cases(case: dict[str, object]) -> None:
    user_home = Path(str(case["user_home"]))
    environ = {str(key): str(value) for key, value in dict(case["environ"]).items()}  # type: ignore[arg-type]
    if case.get("error") is True:
        with pytest.raises(ValueError):
            _ = host_home(environ, user_home=user_home)
    else:
        assert host_home(environ, user_home=user_home) == Path(str(case["expected"]))
