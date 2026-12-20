from pathlib import Path

import pytest

from meiva_meta_harness import cluster


def test_home_label_is_basename():
    assert cluster.home_label(Path("/x/y/.meiva-mytask")) == ".meiva-mytask"
    assert cluster.home_label(Path("/home/someone/.meiva")) == ".meiva"


# meiva:note
# The entry expands what a person typed (`base.paths.expand`); this reader hashes
# the path it is given, so a `~` spelling is its own value rather than a second
# spelling of this process's home.
def test_home_slug_does_not_expand_a_tilde_against_this_users_home():
    assert cluster.home_slug(Path("~/x")) != cluster.home_slug(Path.home() / "x")


def test_home_slug_strips_leading_dots_and_hashes_path():
    slug = cluster.home_slug(Path("/x/.meiva-mytask"))
    base, _, digest = slug.rpartition("-")
    assert base == "meiva-mytask"
    assert len(digest) == 8
    assert all(c in "0123456789abcdef" for c in digest)


def test_home_slug_distinguishes_same_basename():
    a = cluster.home_slug(Path("/a/.meiva-task"))
    b = cluster.home_slug(Path("/b/.meiva-task"))
    assert a != b


def test_home_slug_is_deterministic():
    assert cluster.home_slug(Path("/a/.meiva-task")) == cluster.home_slug(Path("/a/.meiva-task"))


def test_identity_from_url_reads_username():
    assert cluster.identity_from_url("postgresql://meiva_main:pw@h:5433/meiva_main") == "meiva_main"
    assert cluster.identity_from_url("redis://meiva:pw@h:6380/0") == "meiva"


def test_identity_from_url_refuses_usernameless_url():
    with pytest.raises(ValueError, match="carries no username"):
        cluster.identity_from_url("redis://h:6379/0")
    with pytest.raises(ValueError, match="carries no username"):
        cluster.identity_from_url("redis://:pw-only@h:6379/0")
    assert cluster.DATA_PLANE_IDENTITY == "meiva"


def test_identity_from_url_error_redacts_password():
    with pytest.raises(ValueError, match="carries no username") as excinfo:
        cluster.identity_from_url("redis://:FICTIONAL_CREDENTIAL_DO_NOT_USE@127.0.0.1:20028/0")
    assert "FICTIONAL_CREDENTIAL_DO_NOT_USE" not in str(excinfo.value)
    assert "***" in str(excinfo.value)


def test_db_identity_refuses_a_url_without_database():
    with pytest.raises(ValueError, match="names no database"):
        cluster.db_identity("postgresql://meiva@h:5433")


def test_db_identity_reads_the_database_not_a_delivered_login() -> None:
    assert (
        cluster.db_identity("postgresql://meiva_g3_gateway:pw@127.0.0.1:6433/meiva_main")
        == "meiva_main"
    )


def test_db_and_redis_identity_read_supplied_urls():
    assert (
        cluster.db_identity("postgresql://meiva_main:pw@127.0.0.1:5433/meiva_main") == "meiva_main"
    )
    assert cluster.redis_identity("redis://meiva_main:pw@127.0.0.1:6380/0") == "meiva_main"


def test_session_name_has_no_cluster_segment():
    assert cluster.session_name("gateway") == "meiva-gateway"


def test_cluster_id_is_a_stable_one_way_digest_of_the_token():
    first = cluster.cluster_id("token-one")
    assert first == cluster.cluster_id("token-one")
    assert first != cluster.cluster_id("token-two")
    assert len(first) == 16
    assert "token-one" not in first
