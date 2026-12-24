from __future__ import annotations

from meiva_meta_harness.host_deploy.beside_core import BesideCore


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def test_every_failure_is_listed_and_none_stops_the_next_step() -> None:
    clock = _Clock()
    beside = BesideCore(clock, clock.sleep)
    reached: list[str] = []

    def cannot_install() -> None:
        raise OSError("no unit file")

    with beside.step("web"):
        cannot_install()
    with beside.step("bridge"):
        reached.append("bridge")

    def cannot_ask() -> tuple[str, ...]:
        raise OSError("no supervisor")

    beside.expect("bridge", cannot_ask)
    assert reached == ["bridge"]
    assert beside.settle(1.0) == ("web: no unit file", "bridge: no supervisor")


def test_all_services_share_one_deadline() -> None:
    """The caller's request times out by the same number, however many services stay down."""
    clock = _Clock()
    beside = BesideCore(clock, clock.sleep)
    for name in ("web", "browser", "pty-sessions"):
        beside.expect(name, lambda name=name: (f"{name}: down",))
    assert beside.settle(10.0) == ("web: down", "browser: down", "pty-sessions: down")
    assert clock.now <= 10.25


def test_a_service_that_comes_up_in_time_is_not_listed() -> None:
    clock = _Clock()
    beside = BesideCore(clock, clock.sleep)
    beside.expect("web", lambda: () if clock.now >= 2.0 else ("web: down",))
    assert beside.settle(10.0) == ()
    assert clock.now == 2.0
