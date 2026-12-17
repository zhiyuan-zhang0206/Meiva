# meiva:note
# What trace recording reads from configuration, as one value.
#
# `TraceConfig` is built once by the process root that starts recording
# (`agent/process_boot.py`) from `settings.observability`; nothing below it reads Settings.


from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

__all__ = ["TraceConfig", "TraceSettings"]


# meiva:note
# The observability fields recording reads (`ObservabilitySettings` has them all).
class TraceSettings(Protocol):
    @property
    def trace_enabled(self) -> bool: ...

    @property
    def trace_strip_content(self) -> bool: ...

    @property
    def telemetry_otlp_endpoint(self) -> str: ...


# meiva:note
# Whether and how a process records traces.
#
# `enabled` is `MEIVA_TRACE_ENABLED`; `strip_content` keeps LLM content out of spans;
# `endpoint` is the local collector's OTLP/HTTP address. `endpoint_explicit` is whether the operator
# named the endpoint (`MEIVA_TELEMETRY_OTLP_ENDPOINT` is set), which opens export on a home
# that is not the observability station.
@dataclass(frozen=True)
class TraceConfig:
    enabled: bool
    strip_content: bool
    endpoint: str
    endpoint_explicit: bool
    retry_interval_s: float = 300.0

    # meiva:note
    # The recording config of a process's observability settings.
    @classmethod
    def of(cls, observability: TraceSettings, *, endpoint_explicit: bool) -> TraceConfig:
        return cls(
            enabled=observability.trace_enabled,
            strip_content=observability.trace_strip_content,
            endpoint=observability.telemetry_otlp_endpoint,
            endpoint_explicit=endpoint_explicit,
        )

    # meiva:note
    # The environment the traceloop SDK must start with: its ONLY content-tracing switch (there
    # is no Python API equivalent) set to false, unconditionally when `strip_content` is on, since
    # an operator-set true would re-open the 31 GB/h hole. The process root applies it to its own
    # environment before recording is armed.
    def traceloop_environment(self) -> Mapping[str, str]:
        if self.enabled and self.strip_content:
            return {"TRACELOOP_TRACE_CONTENT": "false"}
        return {}
