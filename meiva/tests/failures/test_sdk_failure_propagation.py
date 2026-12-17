from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import meiva
from base.agents.incarnation.host_sdk import HostSDKError, HostSDKRefusal, SendToAgent
from base.agents.incarnation.tests.host_sdk_stub import host_sdk_stub
from base.agents.sdk.tally import SdkCallTally
from base.agents.sdk.tests.sampling_owners import fixed_sampling_owner
from meiva.sdk_surface import meiva_module, metering, process_context
from meiva.tests.fixtures.pin_agent import pin_agent

pytestmark = pytest.mark.usefixtures("sdk_model_owner")


# meiva:note
# An attachment capture owner whose durable capture fails: the emitter failure the recorder
# must attach to the call's own outcome without retrying the body.
class _CaptureThatFails:
    def __init__(self, failure: BaseException) -> None:
        self._failure = failure

    def admit_sdk_call(self) -> "_FailingAdmission":
        return _FailingAdmission(self._failure)

    def capture_local_event(self, event: Any) -> Any:
        raise self._failure


class _FailingAdmission:
    def __init__(self, failure: BaseException) -> None:
        self._failure = failure

    def capture(self, event: Any) -> Any:
        raise self._failure

    def capture_failed(self) -> None:
        return None

    def release(self) -> None:
        return None


def test_installed_send_keeps_the_host_refusal_when_emission_also_fails(unit_home: Path) -> None:
    emission_failure = RuntimeError("SDK emitter code failed")
    sampling = fixed_sampling_owner()
    with host_sdk_stub(lambda _request: HostSDKRefusal(reason="unavailable")) as stub:
        pin_agent(7, owns_loop=False)
        tally = SdkCallTally()
        process_context.bind_context(
            replace(
                meiva.context,
                environ=stub.environ,
                sdk_calls=tally,
                sdk_capture=_CaptureThatFails(emission_failure),
            )
        )
        ledger = metering.install(
            sampling, clients=None, surface=metering.read_surface(meiva_module())
        )
        try:
            with pytest.raises(HostSDKError) as raised:
                meiva.agents.send_message(42, "one logical send", operation_key="op-1")
        finally:
            metering.uninstall(ledger)
            sampling.close()
    assert stub.requests == [
        SendToAgent(target=42, operation_key="op-1", content="one logical send")
    ]
    assert raised.value.__cause__ is None
    assert any("SDK emitter code failed" in note for note in raised.value.__notes__)
    assert tally.snapshot() == {"agents.send_message": 1}
    assert not list((unit_home / "state" / "delivery-outbox").glob("*.json"))
