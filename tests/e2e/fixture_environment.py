from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from playwright.sync_api import Page

__all__ = ["E2EEnv", "isolate_provider_home"]


@dataclass(frozen=True)
class E2EEnv:
    gateway_url: str
    frontend_url: str
    agent_url: str
    page: Page
    agent_id: int


def isolate_provider_home(env: dict[str, str], home: Path, variant: object) -> None:
    if variant == "isolated-provider-home":
        provider_home = home / "provider-records"
        provider_home.mkdir(exist_ok=True)
        env["HOME"] = str(provider_home)
        env["CLAUDE_CONFIG_DIR"] = str(provider_home / ".claude")
        env["CODEX_HOME"] = str(provider_home / ".codex")
