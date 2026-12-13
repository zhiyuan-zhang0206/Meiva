from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from pydantic import UUID7, BaseModel, ConfigDict, Field, JsonValue

from base.api_contracts.runtime_event import ConfirmedSeq

_MAX_BYTES = 1 << 20


class _Label(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    agent: UUID7
    alias: ConfirmedSeq
    label: Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    agents: Annotated[tuple[_Label, ...], Field(max_length=4096)]


class _Roster(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    agents: list[dict[str, JsonValue]]


@dataclass(frozen=True, slots=True)
class LiveChatLabels:
    labels: Mapping[tuple[str, str], str]

    @classmethod
    def load(cls, home: Path, file: Path, *, euid: int) -> LiveChatLabels:
        path = home / file
        parent = path.parent.resolve(strict=True)
        if not parent.is_relative_to(home):
            raise ValueError("Live Chat labels must be under the configured Gateway home")
        data = _read_file(parent / path.name, euid)
        config = _Config.model_validate_json(data)
        if len({entry.agent for entry in config.agents}) != len(config.agents) or len(
            {entry.alias for entry in config.agents}
        ) != len(config.agents):
            raise ValueError("Live Chat labels require unique Agent identities and aliases")
        return cls({(str(entry.agent), entry.alias): entry.label for entry in config.agents})

    def apply(self, raw: bytes) -> bytes:
        roster = _Roster.model_validate_json(raw)
        for row in roster.agents:
            agent, alias = row.get("agent"), row.get("alias")
            if isinstance(agent, str) and isinstance(alias, str):
                label = self.labels.get((agent, alias))
                if label is not None:
                    row["label"] = label
        return roster.model_dump_json().encode()


def _read_file(path: Path, euid: int) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != euid
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > _MAX_BYTES
        ):
            raise ValueError("Live Chat labels must be a bounded, owner-only regular file")
        result = stream.read(_MAX_BYTES + 1)
        if len(result) > _MAX_BYTES:
            raise ValueError("Live Chat labels exceed their size limit")
        return result
