from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Self

from pydantic import (
    UUID7,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    model_validator,
)

from base.api_contracts.runtime_event import ConfirmedSeq

_MAX_BYTES = 1 << 20


type _DisplayText = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
_JSON_OBJECT = TypeAdapter(dict[str, JsonValue])


class _Ancestor(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    alias: ConfirmedSeq
    label: _DisplayText | None = None


class _Metadata(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    agent: UUID7
    alias: ConfirmedSeq
    node: Annotated[str, Field(min_length=1, max_length=128)]
    label: _DisplayText | None = None
    llm_model: _DisplayText | None = None
    reasoning_effort: _DisplayText | None = None
    spawned_at: AwareDatetime | None = None
    parent_alias: ConfirmedSeq | None = None
    ancestors: Annotated[tuple[_Ancestor, ...], Field(min_length=1, max_length=32)] | None = None

    @model_validator(mode="after")
    def validate_facts(self) -> Self:
        chain = [entry.alias for entry in self.ancestors or ()]
        if chain and (chain[0] != self.parent_alias or len(set(chain)) != len(chain)):
            raise ValueError(
                "Live Chat ancestor chains must start at the parent and contain unique aliases"
            )
        if self.alias == self.parent_alias or self.alias in chain:
            raise ValueError("A live Chat Agent cannot be its own ancestor")
        if self.spawned_at is not None and self.spawned_at.utcoffset() != timedelta(0):
            raise ValueError("Live Chat creation time must be in UTC")
        return self

    def projection(self) -> dict[str, JsonValue]:
        return _JSON_OBJECT.validate_python(
            self.model_dump(mode="json", exclude={"agent", "alias", "node"}, exclude_none=True)
        )


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    agents: Annotated[tuple[_Metadata, ...], Field(max_length=4096)]


class _Roster(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    agents: list[dict[str, JsonValue]]
    incomplete_nodes: list[_DisplayText] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class LiveChatLabels:
    metadata: Mapping[tuple[str, str, str], Mapping[str, JsonValue]]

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
        return cls(
            {
                (str(entry.agent), entry.alias, entry.node): entry.projection()
                for entry in config.agents
            }
        )

    def apply(self, raw: bytes) -> bytes:
        roster = _Roster.model_validate_json(raw)
        for row in roster.agents:
            agent, alias, node = row.get("agent"), row.get("alias"), row.get("node")
            if isinstance(agent, str) and isinstance(alias, str) and isinstance(node, str):
                row.update(self.metadata.get((agent, alias, node), {}))
        return roster.model_dump_json(exclude_unset=True).encode()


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
