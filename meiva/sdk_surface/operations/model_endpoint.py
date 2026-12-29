"""SDK model port backed by the Meiva Harness CLI."""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from subprocess import SubprocessError

from base.api_contracts.harness.arp.jsonl import (
    ModelCatalogView,
    ModelsRequest,
    SDKModelRequest,
    SDKModelResult,
)
from meiva.sdk_surface.operations.harness_cli import request_harness

# The first start on a busy CI runner has taken over 15 s.
_CATALOG_TIMEOUT_S = 60


@dataclass(frozen=True)
class ModelEndpoint:
    executable: Path
    environment: Mapping[str, str]
    home: Path

    @property
    def catalog(self) -> ModelCatalogView:
        return self._catalog

    @cached_property
    def _catalog(self) -> ModelCatalogView:
        try:
            return request_harness(
                self.executable,
                self.environment,
                ModelsRequest(version=3, type="models", meiva_home=self.home),
                ModelCatalogView,
                command="--models",
                timeout=_CATALOG_TIMEOUT_S,
            )
        except (OSError, ValueError, SubprocessError) as error:
            raise RuntimeError("Meiva Harness model catalog is unavailable") from error

    def execute(self, request: SDKModelRequest) -> list[str]:
        try:
            result = request_harness(
                self.executable,
                self.environment,
                request,
                SDKModelResult,
                command="--sdk-model",
                timeout=3600,
            )
        except (OSError, ValueError, SubprocessError) as error:
            raise RuntimeError("Meiva Harness model operation failed") from error
        if result.error is not None:
            raise RuntimeError(result.error)
        if len(result.answers) != len(request.targets):
            raise RuntimeError("Meiva Harness model result does not match the request")
        return list(result.answers)
