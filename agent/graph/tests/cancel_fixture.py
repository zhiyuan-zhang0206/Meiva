import pytest

from agent.graph.interrupt import InterruptEvent as InterruptEvent


@pytest.fixture
def fake_cancel_event() -> InterruptEvent:
    return InterruptEvent()
