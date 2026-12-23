from pathlib import Path

from meiva_meta_harness.host.env.names import home_slug


def test_home_slug_does_not_expand_a_tilde_against_this_users_home() -> None:
    assert home_slug(Path("~/x")) != home_slug(Path.home() / "x")
