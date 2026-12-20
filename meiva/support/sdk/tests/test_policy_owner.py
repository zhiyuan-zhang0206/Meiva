import pytest

from meiva.support.sdk.call_policy import SamplingPolicy
from meiva.support.sdk.tests.sampling_owners import sampling_owner


def test_read_serves_the_launch_policy_until_stopped() -> None:
    owner = sampling_owner(SamplingPolicy(sampling_enabled=True, sample_every=3))
    assert owner.read() == SamplingPolicy(sampling_enabled=True, sample_every=3)
    assert owner.close() is True
    with pytest.raises(RuntimeError, match="has stopped"):
        owner.read()


def test_execution_context_closes_the_owner() -> None:
    owner = sampling_owner(SamplingPolicy())
    with owner.execution():
        assert owner.read() == SamplingPolicy()
    assert owner.stopped is True


def test_stop_rejects_a_non_finite_wait() -> None:
    owner = sampling_owner(SamplingPolicy())
    with pytest.raises(ValueError, match="finite"):
        owner.stop(float("inf"))
    assert owner.stopped is False
    owner.close()
