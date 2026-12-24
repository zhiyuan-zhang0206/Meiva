"""A door for tests of what lies behind it: every request is a web page that has to sign in."""

from collections.abc import Iterable

from meiva_meta_harness.browser_http.doors import Admit
from meiva_meta_harness.host.net.browser_origins import Admission, Door, browser_origin_of


def signed_in_web(origins: tuple[str, ...] = ()) -> Admit:
    """Admit every address, with `origins` as the web page's; the origin asked is the addressed one."""

    def admit(scheme: str, peer: str | None, headers: Iterable[tuple[str, str]]) -> Admission:
        said = {name.lower(): value for name, value in headers}
        scheme = said.get("x-forwarded-proto") or scheme
        host = said.get("x-forwarded-host") or said.get("host", "")
        asked = browser_origin_of(f"{scheme}://{host}")
        return Admission(
            frozenset({Door.PUBLIC_WEB}),
            asked if asked in origins else None,
            frozenset(origins),
        )

    return admit
