import asyncio

import pytest

from meiva.support.sdk import call_policy
from meiva.support.sdk import telemetry as sdk_usage_telemetry
from meiva.support.sdk.tally import SdkCallTally
from meiva.support.sdk.tests.sampling_owners import fixed_sampling_owner

# An identity the emitter refuses: the event write fails after the body ran.
_BAD_IDENTITY = {"unexpected": 1}


@pytest.fixture
def sampling_owner() -> call_policy.SamplingPolicyOwner:
    return fixed_sampling_owner()


def test_simple_emit_invalid_identity_is_not_recovered(
    sampling_owner: call_policy.SamplingPolicyOwner,
) -> None:
    with pytest.raises(TypeError, match="unknown SDK caller identity fields"):
        sdk_usage_telemetry.emit(
            "files.write",
            identity=_BAD_IDENTITY,
            sampling_owner=sampling_owner,
        )


@pytest.mark.parametrize("async_call", [False, True])
async def test_successful_body_exposes_an_emit_failure_without_retry(
    async_call: bool,
    sampling_owner: call_policy.SamplingPolicyOwner,
) -> None:
    effects: list[str] = []
    tally = SdkCallTally()

    def body() -> str:
        effects.append("committed")
        return "done"

    async def async_body() -> str:
        return body()

    with pytest.raises(TypeError, match="unknown SDK caller identity fields"):
        if async_call:
            await sdk_usage_telemetry.run_metered_async(
                "files.write",
                async_body,
                (),
                {},
                identity=_BAD_IDENTITY,
                tally=tally,
                sampling_owner=sampling_owner,
            )
        else:
            sdk_usage_telemetry.run_metered(
                "files.write",
                body,
                (),
                {},
                identity=_BAD_IDENTITY,
                tally=tally,
                sampling_owner=sampling_owner,
            )
    assert effects == ["committed"]
    assert tally.snapshot() == {"files.write": 1}


@pytest.mark.parametrize("async_call", [False, True])
@pytest.mark.parametrize("primary_type", [ValueError, asyncio.CancelledError, KeyboardInterrupt])
async def test_emit_secondary_failure_keeps_body_identity_cause_and_tally(
    async_call: bool,
    primary_type: type[BaseException],
    sampling_owner: call_policy.SamplingPolicyOwner,
) -> None:
    primary = primary_type("body outcome")
    cause = LookupError("original cause")
    effects: list[str] = []
    tally = SdkCallTally()

    def body() -> None:
        effects.append("committed")
        raise primary from cause

    async def async_body() -> None:
        body()

    with pytest.raises(primary_type) as raised:
        if async_call:
            await sdk_usage_telemetry.run_metered_async(
                "files.write",
                async_body,
                (),
                {},
                identity=_BAD_IDENTITY,
                tally=tally,
                sampling_owner=sampling_owner,
            )
        else:
            sdk_usage_telemetry.run_metered(
                "files.write",
                body,
                (),
                {},
                identity=_BAD_IDENTITY,
                tally=tally,
                sampling_owner=sampling_owner,
            )
    assert raised.value is primary
    assert primary.__cause__ is cause
    assert any(
        "TypeError" in note and "unknown SDK caller identity fields" in note
        for note in primary.__notes__
    )
    assert effects == ["committed"]
    assert tally.snapshot() == {"files.write": 1}
