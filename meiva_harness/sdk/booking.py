"""Book the model calls of a one-shot SDK operation with the Host that serves the calling Agent.

`understand` and `web.fetch` run in a process of their own, for an Agent on any harness. The Host SDK
socket is what both have, and the Host names the Agent from the calling process, not from the request.
"""

from collections.abc import Callable, Mapping

from base.api_contracts.harness.arp.jsonl import CallUsage
from base.log import logger
from meiva.support.host_sdk import HostSDKError, host_sdk_client


def host_recorder(environ: Mapping[str, str]) -> Callable[[CallUsage], None] | None:
    """`None` in a process no Host started: no Agent's ledger is there to book to."""
    host = host_sdk_client(environ)
    if host is None:
        return None

    def record(call: CallUsage) -> None:
        try:
            host.record_model_call(call)
        except HostSDKError as error:
            logger.error("Model call {} was not booked: {}", call.call_id, error)

    return record
