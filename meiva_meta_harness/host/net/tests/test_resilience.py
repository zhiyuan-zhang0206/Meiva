"""base/host/net/resilience.py — R2-D retry primitives tests.

Covers the four entity contracts: Policy parameterization, the one retry-loop
implementation (retry/aretry), the one classification semantics
(http_classifier + compositional with_ overrides), and the shared jitter /
Retry-After helpers (design-concept.md §4.4).
"""

from __future__ import annotations

import email.message
import io
import random
import urllib.error

import httpx
import pytest

from base.host.net.resilience import (
    ExponentialBackoff,
    Policy,
    aretry,
    extract_retry_after,
    http_classifier,
    jitter_delay,
    jittered,
    retry,
    retry_jittered,
)
from meiva_meta_harness.host.net.tests.resilience_process import report


# meiva:note
# The seeded generator these cases hand the drawing door. It is local because this package may not
# reach `base.clock.tests.seeded_rng`: the clock already reaches host, so that import closes a
# host -> clock cycle. Seeded, so a case that asserts a wait reads the same draw on every run.
def _seeded_rng(seed: int = 0) -> random.Random:
    return random.Random(seed)  # noqa: S311


class _Flaky:
    """Raises ``error`` for the first ``failures`` calls, then returns ``value``."""

    def __init__(self, error: Exception, failures: int, value: object = "ok") -> None:
        self._error = error
        self._remaining = failures
        self.value = value
        self.calls = 0

    def __call__(self) -> object:
        self.calls += 1
        if self._remaining > 0:
            self._remaining -= 1
            raise self._error
        return self.value


def _http_error(status: int, *, retry_after: str | None = None) -> urllib.error.HTTPError:
    hdrs = email.message.Message()
    if retry_after is not None:
        hdrs["Retry-After"] = retry_after
    return urllib.error.HTTPError(
        url="https://example.test/x",
        code=status,
        msg=f"status {status}",
        hdrs=hdrs if retry_after else None,  # type: ignore[arg-type]
        fp=io.BytesIO(b"{}"),
    )


# meiva:note
# Every case here drives the loop through a recorder: a backoff wait lands in `timers.sleeps` and
# nothing sleeps for real. It is local because this package may not reach the clock's manual
# timers (that import closes a host -> clock cycle), and the seam needs nothing more than these two
# methods.
class _RecordingTimers:
    def __init__(self) -> None:
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    async def asleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


@pytest.fixture
def timers() -> _RecordingTimers:
    return _RecordingTimers()


class TestRetry:
    def test_transient_then_success(self, timers: _RecordingTimers) -> None:
        f = _Flaky(urllib.error.URLError("boom"), 2)
        assert retry(Policy(jitter="none", max_attempts=4), sleep=timers.sleep)(f) == "ok"
        assert f.calls == 3

    def test_exhausts_raises_last_error(self, timers: _RecordingTimers) -> None:
        f = _Flaky(urllib.error.URLError("boom"), 100)
        with pytest.raises(urllib.error.URLError):
            retry(Policy(jitter="none", max_attempts=3), sleep=timers.sleep)(f)
        assert f.calls == 3

    def test_permanent_status_not_retried(self, timers: _RecordingTimers) -> None:
        f = _Flaky(_http_error(400), 100)
        with pytest.raises(urllib.error.HTTPError):
            retry(Policy(jitter="none", max_attempts=3), sleep=timers.sleep)(f)
        assert f.calls == 1

    def test_idempotent_false_single_attempt(self, timers: _RecordingTimers) -> None:
        """Non-idempotent: exactly one execution even for retryable errors."""
        f = _Flaky(_http_error(503), 100)
        with pytest.raises(urllib.error.HTTPError):
            retry(
                Policy(jitter="none", idempotent=False, on_final_failure=lambda _e: None),
                sleep=timers.sleep,
            )(f)
        assert f.calls == 1

    def test_on_final_failure_hook_sees_last_error(self, timers: _RecordingTimers) -> None:
        seen: list[Exception] = []
        f = _Flaky(_http_error(500), 100)

        def _hook(exc: Exception) -> None:
            seen.append(exc)

        with pytest.raises(urllib.error.HTTPError):
            retry(
                Policy(jitter="none", max_attempts=2, on_final_failure=_hook), sleep=timers.sleep
            )(f)
        assert len(seen) == 1
        assert isinstance(seen[0], urllib.error.HTTPError)

    def test_backoff_capped(self, timers: _RecordingTimers) -> None:
        f = _Flaky(_http_error(503), 100)
        with pytest.raises(urllib.error.HTTPError):
            retry(
                Policy(
                    max_attempts=5,
                    backoff=ExponentialBackoff(1.0, 2.0, 3.0),
                    jitter="none",
                ),
                sleep=timers.sleep,
            )(f)
        assert timers.sleeps == [1.0, 2.0, 3.0, 3.0]

    def test_retry_after_overrides_backoff(self, timers: _RecordingTimers) -> None:
        f = _Flaky(_http_error(429, retry_after="30"), 100)
        with pytest.raises(urllib.error.HTTPError):
            retry(
                Policy(
                    max_attempts=2,
                    backoff=ExponentialBackoff(1.0, 1.0, 1.0),
                    jitter="none",
                ),
                sleep=timers.sleep,
            )(f)
        assert timers.sleeps == [30.0]


class TestAretry:
    async def test_aretry_transient_then_success(self, timers: _RecordingTimers) -> None:
        f = _Flaky(httpx.ConnectError("boom"), 2)

        async def _call() -> object:
            return f()

        assert (
            await aretry(Policy(jitter="none", max_attempts=4), asleep=timers.asleep)(_call) == "ok"
        )
        assert f.calls == 3

    async def test_aretry_permanent_not_retried(self, timers: _RecordingTimers) -> None:
        f = _Flaky(ValueError("bug"), 100)

        async def _call() -> object:
            return f()

        with pytest.raises(ValueError):
            await aretry(Policy(jitter="none", max_attempts=3), asleep=timers.asleep)(_call)
        assert f.calls == 1

    async def test_aretry_idempotent_false_single_attempt(self, timers: _RecordingTimers) -> None:
        f = _Flaky(_http_error(503), 100)

        async def _call() -> object:
            return f()

        with pytest.raises(urllib.error.HTTPError):
            await aretry(
                Policy(jitter="none", idempotent=False, on_final_failure=lambda _e: None),
                asleep=timers.asleep,
            )(_call)
        assert f.calls == 1


# meiva:note
# A policy declares the wait and the door builds the loop, so the two must agree: the door that
# promises not to draw refuses a policy that asks for noise when the loop is built -- not on the
# first transient failure, which may never come -- and the drawing door takes the generator the
# caller hands it, so one seed decides every wait a test reads.
class TestTheDrawingDoor:
    def test_retry_refuses_a_policy_that_draws(self) -> None:
        with pytest.raises(ValueError, match="retry_jittered"):
            retry(Policy(jitter="agent"))

    async def test_aretry_refuses_a_policy_that_draws(self) -> None:
        with pytest.raises(ValueError, match="retry_jittered"):
            aretry(Policy(jitter="agent"))

    def test_retry_jittered_draws_the_wait_from_its_generator(
        self, timers: _RecordingTimers
    ) -> None:
        policy = Policy(max_attempts=2, jitter="agent", jitter_span=1.0)
        run = retry_jittered(policy, rng=_seeded_rng(), sleep=timers.sleep)
        assert run(_Flaky(urllib.error.URLError("boom"), 1)) == "ok"
        expected = jittered(policy.backoff(0), policy.jitter_span, "agent", rng=_seeded_rng())
        assert timers.sleeps == [expected]


class TestHttpClassifier:
    def test_transient_statuses(self) -> None:
        for code in (429, 500, 502, 503, 504):
            assert http_classifier(_http_error(code)) is True

    def test_permanent_statuses(self) -> None:
        for code in (400, 401, 403, 404, 422):
            assert http_classifier(_http_error(code)) is False

    def test_httpx_status_error(self) -> None:
        exc = httpx.HTTPStatusError(
            "x",
            request=httpx.Request("GET", "https://e/x"),
            response=httpx.Response(503),
        )
        assert http_classifier(exc) is True
        exc400 = httpx.HTTPStatusError(
            "x",
            request=httpx.Request("GET", "https://e/x"),
            response=httpx.Response(400),
        )
        assert http_classifier(exc400) is False

    def test_transport_errors_retryable(self) -> None:
        assert http_classifier(urllib.error.URLError("dns")) is True
        assert http_classifier(httpx.ConnectError("refused")) is True
        assert http_classifier(httpx.ReadTimeout("slow")) is True

    def test_other_exceptions_permanent(self) -> None:
        assert http_classifier(ValueError("bug")) is False
        assert http_classifier(KeyError("k")) is False

    def test_with_permanent_override(self) -> None:
        c = http_classifier.with_(permanent={429})
        assert c(_http_error(429)) is False  # forced permanent
        assert c(_http_error(500)) is True  # base semantics kept
        assert c(_http_error(400)) is False

    def test_with_transient_override(self) -> None:
        c = http_classifier.with_(transient={404})
        assert c(_http_error(404)) is True  # forced transient
        assert c(_http_error(429)) is True  # base semantics kept
        assert c(_http_error(400)) is False


class TestJitter:
    def test_phase_mode_adds_deterministic_phase_only(self) -> None:
        assert jitter_delay(2.0, "phase", phase=1.25, noise=100.0) == 3.25

    def test_relative_mode_scales_delay(self) -> None:
        assert jitter_delay(4.0, "relative", phase=100.0, noise=0.5) == 6.0

    def test_retry_passes_phase_jitter_to_sleep(self) -> None:
        observed = report("phase")
        phase = observed["phase"]
        assert isinstance(phase, (int, float))
        assert observed["result"] == "ok"
        assert observed["waits"] == [1.0 + phase]

    def test_never_negative_when_delay_below_span(self) -> None:
        """`delay < span` must not produce a negative sleep — time.sleep(-x)
        raises ValueError and masks the original exception on the retry path
        (invoke_text's delay comes from a writable
        cluster setting, so this is production-reachable)."""
        for _ in range(200):
            assert jittered(0.5, span=1.0, mode="agent", rng=_seeded_rng()) >= 0.0
            assert jittered(0.5, span=1.0, mode="random", rng=_seeded_rng()) >= 0.0
        assert jittered(0.0, span=5.0, mode="random", rng=_seeded_rng()) >= 0.0


class TestExtractRetryAfter:
    def test_response_headers(self) -> None:
        resp = httpx.Response(429, headers={"Retry-After": "5"})
        exc = httpx.HTTPStatusError("x", request=httpx.Request("GET", "https://e/x"), response=resp)
        assert extract_retry_after(exc) == 5.0

    def test_retry_after_ms(self) -> None:
        resp = httpx.Response(429, headers={"retry-after-ms": "1500"})
        exc = httpx.HTTPStatusError("x", request=httpx.Request("GET", "https://e/x"), response=resp)
        assert extract_retry_after(exc) == 1.5

    def test_urllib_headers_direct(self) -> None:
        hdrs = email.message.Message()
        hdrs["Retry-After"] = "42"
        exc = urllib.error.HTTPError(
            url="https://e/x", code=429, msg="r", hdrs=hdrs, fp=io.BytesIO(b"{}")
        )
        assert extract_retry_after(exc) == 42.0

    def test_over_cap_ignored(self) -> None:
        resp = httpx.Response(429, headers={"Retry-After": "3600"})
        exc = httpx.HTTPStatusError("x", request=httpx.Request("GET", "https://e/x"), response=resp)
        assert extract_retry_after(exc) is None

    def test_no_headers(self) -> None:
        assert extract_retry_after(ValueError("x")) is None
        assert extract_retry_after(_http_error(429)) is None  # hdrs=None


def test_transport_phase_uses_process_not_env_identity() -> None:
    for agent_id in (7, 42):
        observed = report("identity", agent_id=agent_id)
        pid = observed["pid"]
        assert isinstance(pid, int)
        assert observed["phase"] == 10.0 * (pid % 1000) / 1000.0
