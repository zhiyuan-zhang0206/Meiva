"""Is the browser on this cluster's CDP port *ours*?

The browser daemon dials Chrome's DevTools Protocol (`/json/version`), which carries
no field we control, so a 200 answers "a debuggable Chrome is up", never "this
unit's browser is up". Any Chrome that got the port first would read green and
agents would drive the wrong browser.

Even "a debuggable Chrome is up" is not established by the status code alone:
`cdp_unreachable` validates the body, because an orphaned Chrome with a wedged
DevTools endpoint answers 200 with an empty or invalid body.

## Identity comes from the profile, and the port ties it to the answer

Meiva launches Chrome with `--user-data-dir=$MEIVA_HOME/chrome-profile`, a path
under a home that belongs to this install alone. `orphan.py` established that token
as a strictly positive identifier, and `find_cluster_chrome` is the process-table
walk that finds it.

A Chrome of ours *existing* is not evidence that it is the process answering the
port: a Chrome that lost the bind keeps running with its DevTools endpoint dead. So
the conjunction is: CDP answers on the port **and** a Chrome on this cluster's
profile holds a LISTEN socket on that same port.

The two arms are checked in both directions. The walk direction
(`find_cluster_chrome` then per-pid socket reads) has blind spots: a Chrome whose
argv or socket list could not be read. The listener-first direction reads the global
TCP table once (`listener_pid`) and accepts the holder if the walk or its own argv
identifies it. Only a positive identification counts, and an unreadable table falls
back to the walk.

Both walks read this host's process table, so the answer is machine-local.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from functools import partial
from http.client import HTTPResponse
from pathlib import Path

import psutil

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.native_process.ownership import process_argv

from .orphan import find_cluster_chrome, is_cluster_chrome

# meiva:note
# CDP is a loopback JSON dump; anything slower is a wedged browser, which is
# "down" for probe purposes.
_CDP_TIMEOUT_S = 3.0

# meiva:note
# Exceptions meaning "gone, or not ours to read" — the same set `orphan.py` skips
# on, for the same reason: a process we cannot read is one we cannot identify.
# `SystemError` is psutil's macOS C-extension leak of that mid-scan race (see
# orphan.py).
_UNREADABLE = (psutil.NoSuchProcess, psutil.AccessDenied, OSError, SystemError)


def cdp_url(port: int) -> str:
    """The CDP version endpoint for `port` — the one HTTP surface Chrome serves
    without a websocket. Single source for the daemon's port guard."""
    return f"http://127.0.0.1:{port}/json/version"


@dataclass(frozen=True)
class CdpAnswer:
    """One CDP dial's outcome.

    ``reason`` is None when a debuggable Chrome answers 200 *and* serves a real
    `/json/version` payload; otherwise why it did not. ``answered`` records
    whether an HTTP response came back at all, whatever its status or payload:
    an answered dial proves the port has an occupant; a refused connect or a
    timeout proves nothing answered.
    """

    reason: str | None
    answered: bool


# meiva:note
# The status of a GET on `url` and, for a 200, its body. `urlopen` types its answer `Any`; a
# parameter typed with the real `HTTPResponse` takes it without naming the `Any`.
def _get(
    opener: Callable[[str], AbstractContextManager[HTTPResponse]], url: str
) -> tuple[int, bytes]:
    with opener(url) as resp:
        return resp.status, resp.read() if resp.status == 200 else b""


# meiva:note
# GET a fixed loopback CDP URL within `timeout_s`; `urlopen`'s errors propagate.
def fetch_cdp(url: str, timeout_s: float) -> tuple[int, bytes]:
    return _get(partial(urllib.request.urlopen, timeout=timeout_s), url)


# meiva:note
# Validate the HTTP status and body returned by `/json/version` on `url`.
def parse_cdp_version_body(url: str, status: int, body: bytes) -> CdpAnswer:
    if status != 200:
        return CdpAnswer(f"CDP {url} returned HTTP {status}", answered=True)
    try:
        parsed = object_of(json.loads, body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return CdpAnswer(
            f"CDP {url} answered 200 but the body is not JSON — wedged DevTools endpoint",
            answered=True,
        )
    browser = parsed.get("Browser") if is_object_dict(parsed) else None
    if not isinstance(browser, str) or not browser:
        return CdpAnswer(
            f"CDP {url} answered 200 but the body is not a valid /json/version "
            "payload (no Browser field) — wedged DevTools endpoint",
            answered=True,
        )
    return CdpAnswer(None, answered=True)


def cdp_unreachable(port: int) -> CdpAnswer:
    """A debuggable Chrome answers 200 with a real `/json/version` payload on
    `port`; else the reason it did not, and whether anything answered at all.

    A bare 200 is not "a debuggable Chrome is up". A Chrome that survived its
    daemon being killed (main-mini swap-pressure incident: HTTP 200,
    EMPTY body, browser unusable for ~8 minutes) can keep the port answered
    while its DevTools endpoint is wedged. The body must therefore parse as
    JSON and carry the `Browser` field real Chrome always serves, or the
    endpoint is dead for probe purposes.

    Deliberately does not say *whose* Chrome — that is the next question, and
    keeping the two separate is what lets a foreign occupant be reported as a
    different condition from a dead browser.
    """
    url = cdp_url(port)
    try:
        status, body = fetch_cdp(url, _CDP_TIMEOUT_S)
    except urllib.error.HTTPError as exc:
        # meiva:note
        # urlopen RAISES on any non-2xx status — but a status is still an HTTP
        # answer, so it must take the identity path (an occupant holds the
        # port), not the nothing-answered respawnable DOWN.
        return CdpAnswer(f"CDP {url} returned HTTP {exc.code}", answered=True)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return CdpAnswer(f"CDP unreachable on {url}: {type(exc).__name__}: {exc}", answered=False)
    return parse_cdp_version_body(url, status, body)


# meiva:note
# Read `(name, argv)` from a psutil.Process-like object, returning `("", None)` on `_UNREADABLE`.
def read_process_facts(proc: psutil.Process) -> tuple[str, list[str] | None]:
    try:
        return proc.name(), process_argv(proc)
    except _UNREADABLE:
        return "", None


def process_facts(pid: int) -> tuple[str, list[str] | None]:
    """`(name, argv)` for `pid`, with argv None when it cannot be read — the same
    shape `orphan._readable_facts` uses, so a holder that cannot be identified is
    reported, never guessed at."""
    try:
        proc = psutil.Process(pid)
    except _UNREADABLE:
        return "", None
    return read_process_facts(proc)


def listener_pid(port: int) -> int | None:
    """The pid owning the LISTEN socket on `port`, from the global TCP table;
    None when the table cannot be read or nobody listens.

    The listener-first direction of the identity check: whoever owns the LISTEN
    socket is the process the CDP dial actually reaches, so this sidesteps both
    failure modes of the profile-walk direction (a Chrome our walk missed, and a
    per-pid socket read that failed). One table read covers every process, so no
    per-pid handle is needed; on platforms where the table is root-only for
    foreign processes the read still yields our own Chrome's entry, and a failed
    read falls back to the walk direction.
    """
    try:
        conns = psutil.net_connections(kind="tcp")
    except (psutil.Error, OSError):
        return None
    for conn in conns:
        if conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr[1] == port:
            return conn.pid
    return None


# meiva:note
# Check whether a psutil.Process-like object holds a LISTEN socket on `port`, returning None on `_UNREADABLE`.
def read_listens_on(proc: psutil.Process, port: int) -> bool | None:
    try:
        conns = proc.net_connections(kind="tcp")
    except _UNREADABLE:
        return None
    return any(c.status == psutil.CONN_LISTEN and c.laddr and c.laddr[1] == port for c in conns)


def listens_on(pid: int, port: int) -> bool | None:
    """Whether `pid` holds a LISTEN socket on `port`; None when its sockets cannot
    be read.

    None is not False. "Chrome is not the listener" and "we could not look" are
    different facts, and only the first is evidence — the caller reports the
    second as unverified rather than folding it into either verdict.
    """
    try:
        proc = psutil.Process(pid)
    except _UNREADABLE:
        return None
    return read_listens_on(proc, port)


# meiva:note
# Pure resolution of whether our cluster's Chrome owns the LISTEN socket on `port`
# given the already-observed holder, holder process facts, profile walk, and per-pid listening map.
def resolve_our_chrome_holder(
    profile: Path,
    *,
    found: Sequence[int],
    listening: Mapping[int, bool | None],
    holder: int | None,
    holder_facts: tuple[str, Sequence[str] | None],
) -> int | None:
    if holder is not None:
        if holder in found:
            return holder
        name, argv = holder_facts
        return holder if is_cluster_chrome(name, argv, profile) else None
    for pid in found:
        if listening.get(pid):
            return pid
    return None


def _our_chrome_holds_port(port: int, profile: Path, found: list[int]) -> int | None:
    """The pid of this cluster's Chrome owning the LISTEN socket on `port`, if
    any — the identity arms of the alive path collapsed to the pid.

    Listener-first (whoever owns the socket is what the dial reaches), then the
    profile walk; "our Chrome exists" is not "our Chrome holds the port" (see
    the module docstring), so only a positive identification answers. Used by
    the answered-but-unusable-payload branch, where the only question is who
    must clear the port. `found` is the caller's profile walk.
    """
    holder = listener_pid(port)
    holder_facts = (
        process_facts(holder) if holder is not None and holder not in found else ("", None)
    )
    listening = {pid: listens_on(pid, port) for pid in found} if holder is None else {}
    return resolve_our_chrome_holder(
        profile,
        found=found,
        listening=listening,
        holder=holder,
        holder_facts=holder_facts,
    )


# meiva:note
# The pid of this cluster's Chrome owning the LISTEN socket on `port`, if any.
def our_chrome_holds_port(port: int, profile: Path) -> int | None:
    return _our_chrome_holds_port(port, profile, find_cluster_chrome(profile))
