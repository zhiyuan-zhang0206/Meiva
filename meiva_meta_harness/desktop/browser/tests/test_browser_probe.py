"""`meiva_meta_harness.desktop.browser.probe` — the one service whose identity CDP cannot state.

Chrome's DevTools Protocol carries no field we control, so identity is assembled
from two facts this host can observe: a Chrome running on THIS cluster's
`--user-data-dir` (`orphan.find_cluster_chrome`) that is also holding the LISTEN
socket on the CDP port being dialled.

No Chrome is started: the CDP dial and the process facts are stubbed.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import meiva_meta_harness.desktop.browser.probe as probe_mod

_PROFILE = Path("/home/u/.meiva/chrome-profile")
_OURS = ("chrome.exe", [f"--user-data-dir={_PROFILE}", "--no-first-run"])


def _holder(
    *,
    chromes: list[int],
    listening: dict[int, bool | None],
    holder: int | None = None,
    holder_facts: tuple[str, list[str] | None] = ("", None),
) -> int | None:
    return probe_mod.resolve_our_chrome_holder(
        _PROFILE, found=chromes, listening=listening, holder=holder, holder_facts=holder_facts
    )


@contextmanager
def _serve_cdp_once(status: int, body: bytes) -> Generator[int]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        def _handle() -> None:
            try:
                conn, _addr = server.accept()
            except OSError:
                return
            with conn:
                try:
                    conn.recv(4096)
                    head = (
                        f"HTTP/1.1 {status} Stat\r\n"
                        f"Content-Length: {len(body)}\r\n"
                        "Connection: close\r\n\r\n"
                    ).encode("ascii")
                    conn.sendall(head + body)
                except OSError:
                    return

        thread = threading.Thread(target=_handle, daemon=True)
        thread.start()
        try:
            yield port
        finally:
            thread.join(timeout=2.0)


def _closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_our_chrome_that_lost_the_bind_does_not_vouch() -> None:
    assert _holder(chromes=[42], listening={42: False}) is None


def test_unreadable_sockets_are_not_assumed_to_listen() -> None:
    assert _holder(chromes=[42], listening={42: None}) is None


def test_a_listening_chrome_wins_over_an_unreadable_one() -> None:
    assert _holder(chromes=[41, 42], listening={41: None, 42: True}) == 42


def test_the_listener_is_ours_even_when_the_walk_missed_it() -> None:
    assert _holder(chromes=[], listening={}, holder=28408, holder_facts=_OURS) == 28408


def test_a_holder_that_is_not_ours_does_not_vouch() -> None:
    facts = ("firefox.exe", ["--profile", "/elsewhere"])
    assert _holder(chromes=[], listening={}, holder=99, holder_facts=facts) is None


def test_an_unidentifiable_holder_is_never_guessed_at() -> None:
    assert _holder(chromes=[], listening={}, holder=99) is None


def test_the_holder_and_socket_reads_survive_the_psutil_race() -> None:
    """`process_facts` is `_readable_facts` one pid at a time and `listens_on`
    reads the same process: the race must come back as "cannot tell" —
    (("", None)) and None — never as an exception into the probe."""
    race = SystemError("<built-in function proc_cmdline> returned a result with an exception set")

    class _RacingProc:
        def name(self) -> str:
            return ""

        def cmdline(self) -> list[str]:
            raise race

        def net_connections(self, kind: str) -> list[object]:
            raise race

    racing: Any = _RacingProc()
    assert probe_mod.read_process_facts(racing) == ("", None)
    assert probe_mod.read_listens_on(racing, 9222) is None
    assert probe_mod.process_facts(999_999_999) == ("", None)
    assert probe_mod.listens_on(999_999_999, 9222) is None


def test_cdp_200_with_empty_body_is_unreachable() -> None:
    """The swap-pressure shape: HTTP 200 with an EMPTY body. A
    status-only probe called that alive; the body check must call it dead —
    and record that something answered, so identity (not the status) decides
    the verdict."""
    with _serve_cdp_once(200, b"") as port:
        answer = probe_mod.cdp_unreachable(port)
    assert answer.reason is not None
    assert answer.answered is True


def test_cdp_200_with_non_json_body_is_unreachable() -> None:
    with _serve_cdp_once(200, b"<html>not json</html>") as port:
        answer = probe_mod.cdp_unreachable(port)
    assert answer.reason is not None
    assert answer.answered is True


def test_cdp_200_with_json_missing_browser_is_unreachable() -> None:
    with _serve_cdp_once(200, b'{"WebKit-Version": "537.36"}') as port:
        answer = probe_mod.cdp_unreachable(port)
    assert answer.reason is not None
    assert answer.answered is True


def test_an_http_error_status_counts_as_answered() -> None:
    """urlopen raises HTTPError on 4xx/5xx; the status is still an HTTP answer,
    so it takes the identity path (an occupant holds the port) rather than the
    nothing-answered respawnable DOWN, which would churn the browser."""
    with _serve_cdp_once(502, b"") as port:
        answer = probe_mod.cdp_unreachable(port)
    assert answer.answered is True
    assert "502" in (answer.reason or "")


def test_a_refused_dial_is_unanswered() -> None:
    """Nothing answered: the respawnable DOWN, not the identity branch."""
    answer = probe_mod.cdp_unreachable(_closed_port())
    assert answer.reason is not None
    assert answer.answered is False


def test_cdp_200_with_valid_version_body_is_reachable() -> None:
    body = (
        b'{"Browser": "Chrome/150.0.0.0", "Protocol-Version": "1.3", '
        b'"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/x"}'
    )
    with _serve_cdp_once(200, body) as port:
        assert probe_mod.cdp_unreachable(port).reason is None


def test_cdp_url_is_the_one_definition() -> None:
    """The daemon's port guard and this probe dial the same endpoint; a second
    spelling is how they would drift apart."""
    import meiva_meta_harness.desktop.browser.daemon as daemon_mod

    assert probe_mod.cdp_url(9222) == "http://127.0.0.1:9222/json/version"
    assert daemon_mod.cdp_url is probe_mod.cdp_url
