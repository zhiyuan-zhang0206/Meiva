from agent.runtime.control import InterruptEvent as InterruptEvent
from agent.runtime.control import ModelInterruptedError as ModelInterruptedError
from agent.runtime.control import interruptible_model as interruptible_model
from agent.runtime.control import subscribe_interrupt as subscribe_interrupt
from base.agents.messages.inbound import InterruptReason


def interrupt_halt(reason: InterruptReason) -> dict[str, bool]:
    if reason is InterruptReason.RESTART:
        return {"halted": True, "interrupted_by_restart": True}
    return {"halted": True}
