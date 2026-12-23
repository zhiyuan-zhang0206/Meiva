# meiva:note
# `ServiceEndpoint`: where one health daemon listens and records its pid. The composition root that
# launches the daemon builds it; this module reads neither a home nor a setting.
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ServiceEndpoint:
    """One daemon's healthz port and pidfile."""

    name: str
    health_port: int
    pidfile: Path

    def healthz_url(self, host: str = "127.0.0.1") -> str:
        """The `/healthz` URL of this daemon as reached from `host`."""
        return f"http://{host}:{self.health_port}/healthz"
