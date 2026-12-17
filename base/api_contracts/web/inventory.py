from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

SkillLayer = Literal["core", "plugin", "machine", "untracked"]


class SkillView(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "One skill in the load dir, correlated with its registry entry.\n"
                "\n"
                '`modified_locally` is the converge "was hand-edited" signal — the on-disk\n'
                "copy's tree hash no longer matches the `content_hash` converge last wrote\n"
                "(always False for machine/untracked entries, which carry no managed hash).\n"
                "`origin_path` is the source tree a converge-managed copy derives from."
            )
        }
    )

    name: str
    layer: SkillLayer
    enabled: bool
    modified_locally: bool
    origin_path: str | None = None


class SkillsView(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": ("Every top-level directory in this host's skills load dir.")
        }
    )

    skills: list[SkillView]
