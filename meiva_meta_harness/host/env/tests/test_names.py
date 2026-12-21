from pathlib import Path

from meiva_meta_harness.host.env.names import home_slug, session_name


def test_home_slug_does_not_expand_a_tilde_against_this_users_home() -> None:
    assert home_slug(Path("~/x")) != home_slug(Path.home() / "x")


def test_home_slug_strips_leading_dots_and_hashes_path() -> None:
    slug = home_slug(Path("/x/.meiva-mytask"))
    base, _, digest = slug.rpartition("-")
    assert base == "meiva-mytask"
    assert len(digest) == 8


def test_session_name_has_meiva_prefix_and_no_cluster_or_machine() -> None:
    assert session_name("gateway") == "meiva-gateway"
    assert session_name("agent-42") == "meiva-agent-42"
