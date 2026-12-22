from __future__ import annotations

import pytest

from meiva_meta_harness.host.net.browser_origins import browser_origin_of


@pytest.mark.parametrize(
    ("url", "origin"),
    [
        ("https://Public.Example/api/auth/login?x=1", "https://public.example"),
        ("https://public.example:443/", "https://public.example"),
        ("http://public.example:80/", "http://public.example"),
        ("http://192.0.2.2:8800/api", "http://192.0.2.2:8800"),
        ("https://[::1]:443/", "https://[::1]"),
        ("/relative", None),
        ("", None),
        ("https://host:notaport/", None),
    ],
)
def test_the_origin_of_a_url_is_what_a_browser_serializes(url: str, origin: str | None) -> None:
    assert browser_origin_of(url) == origin
