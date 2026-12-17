from __future__ import annotations

import pytest
from pydantic import Field

from base.config.base import EnvSettings


def _registry_with(model: type[EnvSettings]) -> None:
    from base.config import config_registry

    domains = (("synthetic", "Synthetic", model, "agent-runner"),)
    config_registry.validate_domain_models(domains)


class TestRegistryEnforcement:
    def test_per_agent_field_without_lifecycle_is_rejected(self) -> None:
        class Missing(EnvSettings):
            synthetic_knob: int = Field(
                default=1,
                alias="MEIVA_SYNTHETIC_KNOB",
                json_schema_extra={"per_agent": True, "scope": "cluster-default"},
            )

        with pytest.raises(RuntimeError, match="lifecycle=None"):
            _registry_with(Missing)

    def test_per_agent_field_with_unknown_lifecycle_is_rejected(self) -> None:
        class Bogus(EnvSettings):
            synthetic_knob: int = Field(
                default=1,
                alias="MEIVA_SYNTHETIC_KNOB",
                json_schema_extra={
                    "per_agent": True,
                    "scope": "cluster-default",
                    "lifecycle": "sticky",
                },
            )

        with pytest.raises(RuntimeError, match="lifecycle='sticky'"):
            _registry_with(Bogus)

    def test_non_per_agent_field_declaring_lifecycle_is_rejected(self) -> None:

        class Overreach(EnvSettings):
            synthetic_knob: int = Field(
                default=1,
                alias="MEIVA_SYNTHETIC_KNOB",
                json_schema_extra={"scope": "cluster-pinned", "lifecycle": "frozen"},
            )

        with pytest.raises(RuntimeError, match=r"declares lifecycle='frozen'"):
            _registry_with(Overreach)

    @pytest.mark.parametrize("lifecycle", ["frozen", "live"])
    def test_declared_per_agent_field_loads(self, lifecycle: str) -> None:
        class Fine(EnvSettings):
            synthetic_knob: int = Field(
                default=1,
                alias="MEIVA_SYNTHETIC_KNOB",
                json_schema_extra={
                    "per_agent": True,
                    "scope": "cluster-default",
                    "lifecycle": lifecycle,
                },
            )

        _registry_with(Fine)
