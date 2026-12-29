"""Book the model calls of a one-shot SDK operation with the Host that serves the calling Agent.

`understand` and `web.fetch` run in a process of their own, for an Agent on any harness. The Host SDK
socket is what both have, and the Host names the Agent from the calling process, not from the request.
"""

from collections.abc import Callable, Mapping
from pathlib import Path

from base.api_contracts.harness.arp.jsonl import CallUsage
from base.host.env.agent_env import host_sdk_socket_from
from base.log import logger


def host_recorder(environ: Mapping[str, str]) -> Callable[[CallUsage], None] | None:
    """`None` in a process no Host started: no Agent's ledger is there to book to."""
    address = host_sdk_socket_from(environ)
    if address is None:
        return None

    socket_path = Path(address)

    def record(call: CallUsage) -> None:
        from meiva.support.host_sdk import HostSDKClient, HostSDKError

        try:
            HostSDKClient(socket_path).record_model_call(call)
        except HostSDKError as error:
            logger.error("Model call {} was not booked: {}", call.call_id, error)

    return record
