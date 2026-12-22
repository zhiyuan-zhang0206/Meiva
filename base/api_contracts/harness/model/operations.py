"""Provider-independent model metadata and SDK model operations."""

from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal, Protocol, Self

from pydantic import Field, model_validator

from base.api_contracts.harness.model.model_catalog import ModelSpec
from base.api_contracts.harness.model.reasoning_effort import ReasoningEffort
from base.api_contracts.harness.version import HarnessVersion, HarnessWire
from base.host.env.agent_env import ModelOverrides


class ModelFacts(Protocol):
    @property
    def models(self) -> Mapping[str, ModelSpec]: ...

    @property
    def vision_prefixes(self) -> Mapping[str, bool]: ...


class ModelsRequest(HarnessWire):
    version: HarnessVersion
    type: Literal["models"]
    meiva_home: Path

    @model_validator(mode="after")
    def validate_home(self) -> Self:
        if not self.meiva_home.is_absolute():
            raise ValueError("Model catalog requires an absolute Meiva home")
        return self


class ModelCatalogView(HarnessWire):
    version: HarnessVersion
    type: Literal["model_catalog"]
    models: dict[str, ModelSpec]
    vision_prefixes: dict[str, bool]
    credentials: dict[str, str]
    """The name of the provider credential each model needs."""


class UnderstandTarget(HarnessWire):
    prompt: str
    text: str | None
    paths: tuple[str, ...] | None

    @model_validator(mode="after")
    def validate_target(self) -> Self:
        if (self.text is None) == (self.paths is None) or self.paths == ():
            raise ValueError("An understand target requires text or at least one path")
        return self


class _SDKModelRequest(HarnessWire):
    version: HarnessVersion
    meiva_home: Path
    credentials: dict[str, str] = Field(repr=False)
    overrides: ModelOverrides
    timezone: str
    max_concurrent: Annotated[int, Field(gt=0)] | None

    @model_validator(mode="after")
    def validate_home(self) -> Self:
        if not self.meiva_home.is_absolute():
            raise ValueError("Model operation requires an absolute Meiva home")
        return self


class UnderstandRequest(_SDKModelRequest):
    type: Literal["understand"]
    # None leaves each target at the effort configured for its content type.
    effort: ReasoningEffort | None
    targets: tuple[UnderstandTarget, ...]
    workspace: Path
    output_directory: Path | None

    @model_validator(mode="after")
    def validate_paths(self) -> Self:
        if not self.workspace.is_absolute() or (
            self.output_directory is not None and not self.output_directory.is_absolute()
        ):
            raise ValueError("Understand requires absolute workspace and output paths")
        return self


class WebReadRequest(_SDKModelRequest):
    type: Literal["web_read"]
    effort: ReasoningEffort
    targets: tuple[tuple[str, str], ...]
    max_chars: int


type SDKModelRequest = Annotated[UnderstandRequest | WebReadRequest, Field(discriminator="type")]


class SDKModelResult(HarnessWire):
    version: HarnessVersion
    type: Literal["sdk_model_result"]
    answers: tuple[str, ...]
    error: str | None


class ModelEndpoint(Protocol):
    @property
    def home(self) -> Path: ...

    @property
    def catalog(self) -> ModelFacts: ...

    def execute(self, request: SDKModelRequest) -> list[str]: ...
