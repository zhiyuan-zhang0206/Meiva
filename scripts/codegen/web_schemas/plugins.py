from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from base.packages.plugins.manifest import PluginCategory


class ClusterPluginView(BaseModel):
    name: str
    enabled: bool
    description: str
    display_name: str | None = None
    user_toggleable: bool = True
    category: PluginCategory = "extension"
    provider_kinds: list[Literal["llm", "decision"]] = Field(default_factory=list)


class ClusterPluginsView(BaseModel):
    plugins: list[ClusterPluginView]


class ClusterPluginSaved(BaseModel):
    name: str
    enabled: bool
    restart_required: bool
