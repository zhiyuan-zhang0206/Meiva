import pytest

from base.packages.skills.names import (
    SkillIdentity,
    SkillIdentityMismatch,
    find,
    match_key,
)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("meiva-goal", "meiva_goal"),
        ("meiva-memory:consolidation", "meiva_memory.consolidation"),
    ],
)
def test_match_key_folds_every_spelling_of_one_name(name: str, expected: str) -> None:
    assert match_key(name) == expected


def test_find_maps_an_inbound_spelling_onto_the_real_one() -> None:
    assert find("meiva-goal", ["meiva_goal", "gmail"]) == "meiva_goal"
    assert find("meiva_goal", ["meiva-goal", "gmail"]) == "meiva-goal"


def test_find_returns_none_on_an_ambiguous_pool() -> None:
    assert find("foo-bar_baz", ["foo-bar-baz", "foo_bar_baz"]) is None


def test_identity_verify_raises_on_mismatch() -> None:
    with pytest.raises(SkillIdentityMismatch):
        SkillIdentity.from_dir("page-ocr").verify(SkillIdentity.from_frontmatter("page"))
