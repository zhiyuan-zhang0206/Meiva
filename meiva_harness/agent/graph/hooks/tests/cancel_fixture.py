import pytest

from meiva_harness.agent.graph.interrupt import InterruptEvent


@pytest.fixture
def fake_cancel_event() -> InterruptEvent:
    return InterruptEvent()
