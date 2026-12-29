"""Requests and replies on the Host capability socket."""

from typing import Literal

from base.api_contracts.harness.arp.jsonl import CallUsage
from base.api_contracts.host.capabilities.host_capability_wire import (
    SdkWire,
)


class RecordModelCall(SdkWire):
    action: Literal["record_model_call"] = "record_model_call"
    call: CallUsage


class ModelCallRecorded(SdkWire):
    result: Literal["model_call_recorded"] = "model_call_recorded"
