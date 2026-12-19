from __future__ import annotations

import pytest

from scripts.codegen import android_notification_contract as contract


def _fixture() -> contract.NotificationFixture:
    return contract.NotificationFixture.model_validate_json(
        contract.FIXTURE_PATH.read_text(encoding="utf-8")
    )


def test_the_checked_in_kotlin_contract_matches_the_shared_fixture() -> None:
    fixture = _fixture()
    assert contract.OUT_PATH.read_text(encoding="utf-8") == contract.render_contract(fixture)
    click = fixture.android_click
    rendered = contract.render_contract(fixture)
    assert click.pending_keys == ["tag", "agent"]
    assert click.payload_separator == "\n"
    assert 'const val PAYLOAD_SEPARATOR = "\\n"' in rendered


def test_the_generator_rejects_a_changed_pending_key_set() -> None:
    fixture = _fixture()
    broken = fixture.model_copy(
        update={
            "android_click": fixture.android_click.model_copy(
                update={"pending_keys": ["agent", "tag"]}
            )
        }
    )
    with pytest.raises(ValueError):
        _ = contract.render_contract(broken)
