# meiva:note
# The one place a provider request leaves the process: it waits its turn at the rate limiter,
# sends the request through the shared retry policy, and turns an HTTP, connection or JSON
# failure into the caller's error type. The provider specifies the request as a value.
# meiva:link meiva/web/docs/providers.md

from __future__ import annotations

import http.client
import json
import logging
import random
import threading
import urllib.error
import urllib.parse
import urllib.request

from base.clock import Timers
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.net.resilience import Policy, retry_jittered
from base.lm.web.http.errors import WebError
from base.lm.web.http.failures import (
    connection_failed_message,
    http_failed_message,
    non_json_message,
    non_object_message,
)
from base.lm.web.http.pacing import reserve
from base.lm.web.http.policy import WEB_READ_POLICY
from base.lm.web.http.request import HttpRequest

__all__ = ["RateLimiter", "send_json"]

_log = logging.getLogger(__name__)

_DETAIL_MAX = 200


# meiva:note
# Reserves request slots `1/qps` seconds apart across the threads of one batch; late wake-ups
# and network scheduling can compress actual request gaps. A qps of zero or below does not pace.
class RateLimiter:
    # meiva:note
    # `timers` is the clock the slot spacing is measured and waited on, handed in with the deps of
    # the batch that paces on it: a limiter that read the process clock itself would pace a caller
    # that brought its own.
    def __init__(self, qps: float, *, timers: Timers) -> None:
        self._interval = 1.0 / qps if qps > 0 else 0.0
        self._timers = timers
        self._lock = threading.Lock()
        self._next_at = 0.0

    def acquire(self) -> None:
        if not self._interval:
            return
        timers = self._timers
        with self._lock:
            slot = reserve(self._next_at, timers.monotonic(), self._interval)
            self._next_at = slot.next_at
        if slot.wait > 0:
            timers.sleep(slot.wait)


def _url(request: HttpRequest) -> str:
    url = request.url + urllib.parse.quote(request.suffix, safe=":/?#&=.@+_")
    return f"{url}?{urllib.parse.urlencode(request.query)}" if request.query else url


# meiva:note
# The endpoint of a request comes from configuration, which is why the scheme is not checked
# here: each provider's default is an https literal and a user may point it at a relay.
# The page URL of a reader request is quoted so spaces and non-ASCII query text survive; the
# safe set keeps common URL characters to avoid double encoding.
# meiva:note
# `urlopen` is declared `-> Any` by typeshed, and an http(s) endpoint answers with an
# `HTTPResponse`; the answer is narrowed here, once, so `_read` holds a type it can read. An
# endpoint that answers something else is a configuration mistake, not a transient failure, so it
# is reported as a `WebError` naming the object rather than retried.
def _open(prepared: urllib.request.Request, timeout_s: float) -> http.client.HTTPResponse:
    raw = object_of(urllib.request.urlopen, prepared, timeout=timeout_s)
    if not isinstance(raw, http.client.HTTPResponse):
        raise WebError(f"the request answered {type(raw).__name__}, not an HTTP response")
    return raw


def _read(request: HttpRequest, timeout_s: float) -> bytes:
    prepared = urllib.request.Request(  # noqa: S310
        _url(request), data=request.data, headers=dict(request.headers), method=request.method
    )
    with _open(prepared, timeout_s) as response:
        return response.read()


# meiva:note
# Send `request` and decode the JSON answer. A transient failure is retried by the shared web
# read policy; an HTTP status, a refused connection or a body that is not JSON raises
# `error_type` with the failure worded by `failures.py`. `provider_json` selects the message of a JSON
# error body over the whole body; a `pacer` is awaited before every attempt. The read policy
# spreads its retries, so the loop draws from the caller's `rng` -- the process generator the
# wiring hands every request through `FetchDeps`/`SearchDeps`.
def send_json(
    request: HttpRequest,
    *,
    timeout_s: float,
    label: str,
    error_type: type[WebError],
    provider_json: bool,
    pacer: RateLimiter | None,
    rng: random.Random,
    policy: Policy = WEB_READ_POLICY,
) -> dict[str, object]:
    def attempt() -> bytes:
        if pacer is not None:
            pacer.acquire()
        return _read(request, timeout_s)

    try:
        answer = object_of(json.loads, retry_jittered(policy, rng=rng)(attempt))
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        _log.warning(
            "%s HTTP %s after %d attempts: %s",
            label,
            e.code,
            WEB_READ_POLICY.max_attempts,
            detail[:_DETAIL_MAX],
        )
        raise error_type(
            http_failed_message(label, e.code, detail, provider_json=provider_json)
        ) from e
    except urllib.error.URLError as e:
        _log.warning(
            "%s connection failed after %d attempts: %s",
            label,
            WEB_READ_POLICY.max_attempts,
            e.reason,
        )
        raise error_type(connection_failed_message(label, e.reason)) from e
    except json.JSONDecodeError as e:
        raise error_type(non_json_message(label, e)) from e
    if not is_object_dict(answer):
        raise error_type(non_object_message(label, type(answer).__name__))
    return answer
