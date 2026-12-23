# meiva:note
# Give every test process a usage clock.
#
# Metered usage is stamped with the process clock the boot seam binds (`base.telemetry.process_now`),
# and a pytest process runs no boot seam: a test that meters a call would otherwise fail before it
# reaches what it proves. The fixture binds the real clock for the test and puts the previous
# binding back afterwards, so a test that binds its own clock (`bind_process_clock`) still wins, and
# a test that asserts the unbound failure clears the slot itself.
#
# It is function-scoped autouse and touches no other slot: the bound agent stays what each test
# makes it, and the leak guard compares none of this module state.

from __future__ import annotations

from collections.abc import Iterator

import pytest

__all__ = ["process_event_clock"]


@pytest.fixture(autouse=True)
def process_event_clock() -> Iterator[None]:
    from base import telemetry
    from base.clock.tests.fakes import system_clock

    previous = telemetry.process_state["now"]
    if previous is None:
        telemetry.process_state["now"] = system_clock().now
    try:
        yield
    finally:
        telemetry.process_state["now"] = previous
