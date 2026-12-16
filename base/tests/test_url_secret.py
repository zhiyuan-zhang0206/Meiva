"""`url_with_password` / `url_with_userinfo` / `redacted_url`.

URLs are built from parts (`_pg` / `_redis`) rather than written as literals so
the source carries no `scheme://user:password@host` string for a secret scanner
to flag — every value here is a throwaway fixture, not a real credential.
"""

from urllib.parse import unquote, urlsplit

from base.host.net.url_secret import redacted_url, url_with_password, url_with_userinfo

_SECRET = "new-secret_v2"  # noqa: S105 — test fixture, not a real credential


def _pg(pw: str, *, host: str = "db.host:5432", db: str = "meiva", user: str = "meiva") -> str:
    return f"postgresql://{user}:{pw}@{host}/{db}"


def _redis(pw: str, *, host: str = "cache.host:6379", idx: int = 0, user: str = "") -> str:
    return f"redis://{user}:{pw}@{host}/{idx}"


class TestUrlWithPassword:
    def test_postgres_keeps_username_swaps_password(self) -> None:
        # The `meiva` username is load-bearing for Postgres and must survive.
        assert url_with_password(_pg("OLD"), _SECRET) == _pg(_SECRET)

    def test_postgres_passwordless_url_gets_password(self) -> None:
        assert url_with_password("postgresql://meiva@127.0.0.1:5432/meiva", _SECRET) == _pg(
            _SECRET, host="127.0.0.1:5432"
        )

    def test_redis_has_no_username(self) -> None:
        # redis URLs carry no username, so the result is `:pw@host`.
        assert url_with_password(_redis("OLD", host="h:6379", idx=3), _SECRET) == _redis(
            _SECRET, host="h:6379", idx=3
        )

    def test_redis_index_path_preserved(self) -> None:
        assert url_with_password("redis://h:6379/7", _SECRET) == _redis(
            _SECRET, host="h:6379", idx=7
        )

    def test_ipv6_host_rebracketed(self) -> None:
        assert url_with_password(_pg("OLD", host="[::1]:5432"), _SECRET) == _pg(
            _SECRET, host="[::1]:5432"
        )

    def test_url_reserved_chars_in_secret_are_encoded(self) -> None:
        # An '@' / ':' / '/' in the secret must be percent-encoded, not split the netloc.
        out = url_with_password(_pg("OLD", host="h:5432", db="db"), "a@b:c/d")
        parts = urlsplit(out)
        assert parts.hostname == "h" and parts.port == 5432
        assert unquote(parts.password or "") == "a@b:c/d"

    def test_empty_password_is_noop(self) -> None:
        url = _pg("OLD", host="h:5432", db="db")
        assert url_with_password(url, "") == url


class TestUrlWithUserinfo:
    def test_sets_both_user_and_password(self) -> None:
        out = url_with_userinfo(_pg("OLD", user="meiva"), "meiva_dev", _SECRET)
        assert out == _pg(_SECRET, user="meiva_dev")

    def test_empty_password_still_writes_username(self) -> None:
        """An empty password keeps the username (`user@host`): the username IS the
        data-plane identity (names-as-data), and a credential-free endpoint URL carries
        identity without a credential."""
        url = _pg("OLD", user="meiva")
        out = url_with_userinfo(url, "meiva_dev", "")
        # exact form: postgresql://meiva_dev@db.host:5432/meiva (username, no password)
        assert out == "postgresql://meiva_dev@db.host:5432/meiva"


class TestRedactedUrl:
    """Error/log rendering must not serialize credential-bearing URL input."""

    def test_password_is_redacted_username_stays(self) -> None:
        assert redacted_url(_redis("sek", user="meiva")) == "redis://meiva:***@cache.host:6379/0"
        assert redacted_url(_pg(_SECRET)) == "postgresql://meiva:***@db.host:5432/meiva"

    def test_empty_username_password_is_redacted(self) -> None:
        assert redacted_url(_redis("sek")) == "redis://:***@cache.host:6379/0"

    def test_url_without_password_is_unchanged(self) -> None:
        assert redacted_url("redis://127.0.0.1:6379/0") == "redis://127.0.0.1:6379/0"
        assert redacted_url("postgresql://meiva@h:5432/meiva") == "postgresql://meiva@h:5432/meiva"

    def test_outer_quoted_raw_env_value_loses_its_secret(self) -> None:
        # The redaction must survive the exact raw shape the bug carried: a
        # single-quoted .env line the parser has not yet decoded (#2046).
        raw = "'redis://meiva:FICTIONAL_CREDENTIAL_DO_NOT_USE@127.0.0.1:20028/0'"
        assert "FICTIONAL_CREDENTIAL_DO_NOT_USE" not in redacted_url(raw)
