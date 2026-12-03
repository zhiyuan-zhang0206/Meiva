from typing import Any, cast

import pytest

from base.packages.plugins import manifest as pm
from base.packages.plugins.manifest import ManifestError


def _ui(**contributions: object) -> dict[str, object]:
    manifest = pm.validate(
        cast(
            dict[str, Any],
            {
                "apiVersion": 2,
                "name": "acme",
                "version": "1.0.0",
                "engines": {"meiva": ">=0.1.0"},
                "contributions": {"ui": contributions},
            },
        )
    )
    return cast(dict[str, object], manifest.contributions["ui"])


def _rejects(match: str, **contributions: object) -> None:
    with pytest.raises(ManifestError, match=match):
        _ui(**contributions)


def test_full_declaration_normalizes() -> None:
    parsed = _ui(
        stats=[
            {"id": "codex-zhang0206", "label": "Codex · zhiyuan0206"},
            {"id": "deepseek-balance", "label": "DeepSeek balance"},
        ],
        statsFace="ui_stats.py",
    )
    assert parsed == {
        "stats": [
            {"id": "codex-zhang0206", "label": "Codex · zhiyuan0206"},
            {"id": "deepseek-balance", "label": "DeepSeek balance"},
        ],
        "statsFace": "ui_stats.py",
    }


def test_ui_is_a_declared_contribution_key() -> None:
    assert "ui" in pm.CONTRIBUTION_KEYS
    assert _ui() == {}


def test_stat_cards_keep_declaration_order() -> None:
    parsed = _ui(
        stats=[
            {"id": "b", "label": "B"},
            {"id": "a", "label": "A"},
        ]
    )
    assert parsed == {"stats": [{"id": "b", "label": "B"}, {"id": "a", "label": "A"}]}


def test_stat_card_id_keys_the_value_row() -> None:
    _rejects("must match", stats=[{"id": "Codex A", "label": "x"}])
    _rejects("must match", stats=[{"id": "-lead", "label": "x"}])
    _ui(stats=[{"id": "codex-zhang0206", "label": "x"}, {"id": "a_b-1", "label": "y"}])


def test_stat_card_duplicate_and_fields() -> None:
    _rejects("duplicate status card", stats=[{"id": "a", "label": "x"}, {"id": "a", "label": "y"}])
    _rejects("missing required field", stats=[{"id": "a"}])
    _rejects("unknown field", stats=[{"id": "a", "label": "x", "icon": "zap"}])
    _rejects("expected a list", stats={"id": "a"})
    _rejects("expected an object", stats=["a"])


@pytest.mark.parametrize("retired_key", ["widgets", "nav", "themes", "agentInspect"])
def test_unknown_and_retired_contribution_types_fail(retired_key: str) -> None:
    empty: list[object] = []
    _rejects(f"unknown contribution type {retired_key!r}", **{retired_key: empty})


def test_ui_must_be_an_object() -> None:
    with pytest.raises(ManifestError, match=r"contributions\.ui must be an object"):
        pm.validate(
            cast(
                dict[str, Any],
                {
                    "apiVersion": 2,
                    "name": "acme",
                    "version": "1.0.0",
                    "engines": {"meiva": ">=0.1.0"},
                    "contributions": {"ui": ["stats"]},
                },
            )
        )


def test_every_problem_is_reported_at_once() -> None:
    with pytest.raises(ManifestError) as exc:
        _ui(
            stats=[{"id": "Bad ID", "label": "x"}, {"id": "ok", "label": ""}],
            statsFace="../bad.py",
        )
    text = str(exc.value)
    assert "stats[0].id" in text
    assert "stats[1].label" in text
    assert "statsFace" in text


def test_ui_stats_face_valid() -> None:
    parsed = _ui(statsFace="ui_stats.py")
    assert parsed == {"statsFace": "ui_stats.py"}


def test_ui_stats_face_invalid() -> None:
    _rejects("statsFace", statsFace="../bad.py")
    _rejects("statsFace", statsFace=".hidden.py")
    _rejects("statsFace", statsFace="subdir/ui_stats.py")
