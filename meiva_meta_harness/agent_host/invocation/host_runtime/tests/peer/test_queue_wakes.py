import asyncio
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.host_runtime.serve.queue_workers import QueueWake


async def test_commit_from_a_worker_thread_wakes_only_its_registered_agent() -> None:
    inbox = QueueWake(asyncio.get_running_loop())
    sender, other = UUID(int=1), UUID(int=2)
    sender_signal, other_signal = inbox.register(sender), inbox.register(other)
    assert sender_signal.is_set() and other_signal.is_set()
    sender_signal.clear()
    other_signal.clear()

    await asyncio.to_thread(inbox.wake, sender)
    assert sender_signal.is_set()
    assert not other_signal.is_set()

    inbox.stop()
    assert other_signal.is_set()
