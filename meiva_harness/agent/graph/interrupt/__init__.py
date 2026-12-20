from base.agents.messages.inbound import InterruptReason
from meiva_harness.agent.runtime.control import InterruptEvent as InterruptEvent
from meiva_harness.agent.runtime.control import ModelInterruptedError as ModelInterruptedError
from meiva_harness.agent.runtime.control import interruptible_model as interruptible_model
from meiva_harness.agent.runtime.control import subscribe_interrupt as subscribe_interrupt


def interrupt_halt(reason: InterruptReason) -> dict[str, bool]:
    if reason is InterruptReason.RESTART:
        return {"halted": True, "interrupted_by_restart": True}
    return {"halted": True}
