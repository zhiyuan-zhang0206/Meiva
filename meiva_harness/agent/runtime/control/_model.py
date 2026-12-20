import asyncio
from collections.abc import Awaitable

from base.agents.messages.inbound import InterruptReason
from base.native_process.runtime_incarnation import StopRequest


# meiva:note
# An abort event retaining the first observed cause through cleanup. Setting the event never
# claims or applies the durable command, and a later command cannot relabel an execution that
# was already interrupted.
class InterruptEvent(asyncio.Event):
    def __init__(self) -> None:
        super().__init__()
        self.reason = InterruptReason.USER
        self.request: StopRequest | None = None
        self.command_id: int | None = None
        self.effect_confirmed = False

    def set_request(self, request: StopRequest) -> None:
        if not self.is_set():
            self.request = request
            self.set(request.reason)

    def set(
        self, reason: InterruptReason = InterruptReason.USER, *, command_id: int | None = None
    ) -> None:
        if not self.is_set():
            self.reason = reason
            self.command_id = command_id
            super().set()


# meiva:note
# A model operation settled without a result; claim still owns the command.
class ModelInterruptedError(Exception):
    def __init__(self, reason: InterruptReason) -> None:
        super().__init__(f"interrupted by {reason.value}")
        self.reason = reason


# meiva:note
# Races side-effect-free model work against a durable interruption. The same-tick race belongs
# to cancellation. The owned operation settles before control returns to claim; the host's
# external stop boundary owns escalation if a provider refuses to unwind.
async def interruptible_model[T](
    operation: Awaitable[T],
    event: asyncio.Event,
) -> T:
    # meiva:note
    # The bounded owner inspects the original error after both tasks settle. Letting TaskGroup
    # raise it would cancel its sibling and wrap its identity.
    async def observed_operation() -> tuple[T] | BaseException:
        try:
            return (await operation,)
        except BaseException as error:
            return error

    async with asyncio.TaskGroup() as tasks:
        task = tasks.create_task(observed_operation())
        interrupted = tasks.create_task(event.wait())
        try:
            done, _ = await asyncio.wait({task, interrupted}, return_when=asyncio.FIRST_COMPLETED)
            cancelled = interrupted in done
        finally:
            task.cancel()
            interrupted.cancel()
    outcome = task.result()
    if isinstance(outcome, BaseException) and (
        not cancelled or not isinstance(outcome, asyncio.CancelledError)
    ):
        raise outcome
    if cancelled:
        if isinstance(event, InterruptEvent):
            event.effect_confirmed = True
        raise ModelInterruptedError(
            event.reason if isinstance(event, InterruptEvent) else InterruptReason.USER
        )
    if isinstance(outcome, BaseException):
        raise outcome
    return outcome[0]
