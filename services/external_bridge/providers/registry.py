from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import httpx

from base.lm.harness.antigravity.rpc import HttpAgyConversationPort
from base.lm.harness.antigravity.transcript import record_paths
from base.lm.harness.session import AttachedRuntimeAdapter

from .antigravity import AntigravityRuntimeAdapter

SUPPORTED_PROVIDERS: Final[tuple[str, ...]] = ("antigravity",)
PLANNED_PROVIDERS: Final[tuple[str, ...]] = ("claude", "codex")


@dataclass(frozen=True, slots=True)
class ProviderBuildOptions:
    provider: str
    make_uuid: Callable[[], str]
    ls_address: str | None = None
    csrf_token: str | None = None
    environ: Mapping[str, str] | None = None
    http_client: httpx.AsyncClient | None = None
    timeout_s: float = 5.0
    home_dir: Path | None = None
    app_data_dir: Path | None = None


def build_provider_adapter(options: ProviderBuildOptions) -> AttachedRuntimeAdapter:
    name = options.provider.strip().lower()
    if name == "antigravity":
        app_data_dir = options.app_data_dir
        if app_data_dir is None and options.home_dir is not None:
            app_data_dir = options.home_dir / ".gemini" / "antigravity"
        port = HttpAgyConversationPort.from_endpoint(
            ls_address=options.ls_address,
            csrf_token=options.csrf_token,
            environ=options.environ,
            http_client=options.http_client,
            timeout_s=options.timeout_s,
            home_dir=options.home_dir,
            app_data_dir=app_data_dir,
        )
        return AntigravityRuntimeAdapter(port=port, make_uuid=options.make_uuid)
    if name in PLANNED_PROVIDERS:
        raise NotImplementedError(
            f"Provider {name!r} is reserved as a future AttachedRuntimeAdapter extension; "
            f"currently implemented providers: {', '.join(SUPPORTED_PROVIDERS)}"
        )
    raise ValueError(
        f"Unknown external bridge provider {options.provider!r}; "
        f"expected one of: {', '.join(SUPPORTED_PROVIDERS)}"
    )


def default_transcript_path(
    provider: str,
    session_id: str,
    *,
    app_data_dir: Path | None = None,
    home_dir: Path | None = None,
) -> Path:
    name = provider.strip().lower()
    if name == "antigravity":
        if app_data_dir is None:
            if home_dir is None:
                raise ValueError("antigravity transcript path requires app_data_dir or home_dir")
            app_data_dir = home_dir / ".gemini" / "antigravity"
        full, _ = record_paths(app_data_dir / "brain", session_id)
        return full
    raise ValueError(
        f"No default transcript path resolver for provider {provider!r}; pass --transcript-path"
    )
