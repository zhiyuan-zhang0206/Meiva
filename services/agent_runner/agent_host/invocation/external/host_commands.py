from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue

from base.agents.incarnation.identity import parse_agent_uuid
from base.api_contracts.agent_contract import Harness
from base.api_contracts.web.commands import CommandItem
from base.packages.composer_commands import CommandCatalog
from base.packages.skills.names import match_key
from base.packages.skills.tree import Skill
from meiva import skills as meiva_skills

_HARNESS_FORBIDDEN_COMMANDS = frozenset({"compact"})
type JSONAnswer = tuple[int, bytes, str]
type SkillLoader = Callable[[Path, Mapping[str, str]], Sequence[Skill]]
type CommandsForward = Callable[[Literal["commands"], UUID, bytes], Awaitable[JSONAnswer | None]]


class _CommandsQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=False)
    agent: UUID | None = None


class _ScopedCommandsEnvelope(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=False)
    action: str
    agent: UUID
    generation: int
    values: dict[str, JsonValue]


def _json(status: int, payload: dict[str, object]) -> JSONAnswer:
    return status, json.dumps(payload).encode(), "application/json"


def _default_load_skills(home: Path, environ: Mapping[str, str]) -> Sequence[Skill]:
    return meiva_skills.names_under(home=home, environ=environ)


# meiva:note
# An external harness's launch facts are the environment the host launched it with; the
# catalog reads its flags through this reader, never through a home's `.env`.
def _launch_reader(environ: Mapping[str, str]) -> Callable[[str, str], object]:
    from base.config.environment_read import environment_field_reader

    return environment_field_reader(environ)


def skills_disabled(sdk_disable: Sequence[str]) -> bool:
    return any(entry == "skills" for entry in sdk_disable)


def list_host_commands(
    *,
    home: Path,
    environ: Mapping[str, str],
    allow_compact: bool = True,
    sdk_disable: Sequence[str] = (),
    load_skills: SkillLoader = _default_load_skills,
) -> list[CommandItem]:
    skills_fn = tuple if skills_disabled(sdk_disable) else partial(load_skills, home, environ)
    catalog = CommandCatalog.system(skills=skills_fn, home=home, read_field=_launch_reader(environ))
    items: list[CommandItem] = []
    for cmd in catalog.discover():
        if not allow_compact and match_key(cmd["name"]) in _HARNESS_FORBIDDEN_COMMANDS:
            continue
        items.append(
            CommandItem(
                name=cmd["name"],
                description=cmd["description"],
                instruction_hint=cmd["instruction_hint"],
            )
        )
    return items


@dataclass(frozen=True, slots=True)
class HostCommands:
    home: Path
    environ: Mapping[str, str]
    sdk_disable: Mapping[UUID, tuple[str, ...]] = field(default_factory=dict[UUID, tuple[str, ...]])
    load_skills: SkillLoader = _default_load_skills

    @classmethod
    def from_entries(
        cls,
        home: Path,
        environ: Mapping[str, str],
        entries: Sequence[_SdkDisableEntry],
    ) -> HostCommands:
        return cls(
            home=home, environ=environ, sdk_disable={e.agent: e.sdk_disable for e in entries}
        )

    def list_items(
        self,
        *,
        allow_compact: bool = True,
        sdk_disable: Sequence[str] = (),
    ) -> list[CommandItem]:
        return list_host_commands(
            home=self.home,
            environ=self.environ,
            allow_compact=allow_compact,
            sdk_disable=sdk_disable,
            load_skills=self.load_skills,
        )

    def for_agent(self, agent: UUID, *, harness: Harness | None) -> list[CommandItem]:
        return self.list_items(
            allow_compact=harness is Harness.MEIVA,
            sdk_disable=self.sdk_disable.get(agent, ()),
        )

    def response(
        self,
        *,
        allow_compact: bool = True,
        sdk_disable: Sequence[str] = (),
    ) -> JSONAnswer:
        items = self.list_items(allow_compact=allow_compact, sdk_disable=sdk_disable)
        return _json(200, {"commands": [item.model_dump(mode="json") for item in items]})

    def agent_response(self, agent: UUID, *, harness: Harness | None) -> JSONAnswer:
        items = self.for_agent(agent, harness=harness)
        return _json(200, {"commands": [item.model_dump(mode="json") for item in items]})


async def _local_response(commands: HostCommands | None, *, allow_compact: bool) -> JSONAnswer:
    if commands is None:
        return _json(200, {"commands": []})
    return await asyncio.to_thread(commands.response, allow_compact=allow_compact)


async def read_host_commands(
    commands: HostCommands | None,
    agents: Mapping[UUID, Harness],
    require_agent: Callable[[UUID], UUID],
    body: bytes,
    *,
    resolve_external: Callable[[str], object | None] | None = None,
    operator: CommandsForward | None = None,
) -> JSONAnswer:
    query = _CommandsQuery.model_validate_json(body)
    if query.agent is None:
        return await _local_response(commands, allow_compact=True)
    agent = parse_agent_uuid(query.agent)
    if resolve_external is not None and await asyncio.to_thread(resolve_external, str(agent)):
        return await _local_response(commands, allow_compact=False)
    if operator is not None:
        result = await operator("commands", agent, body)
        if result is not None:
            if result[0] == 503 and commands is not None:
                return await asyncio.to_thread(
                    commands.agent_response, agent, harness=agents.get(agent)
                )
            return result
    _ = require_agent(agent)
    if commands is None:
        return _json(200, {"commands": []})
    return await asyncio.to_thread(commands.agent_response, agent, harness=agents[agent])


async def apply_operator_commands(
    commands: HostCommands | None,
    agents: Mapping[UUID, Harness],
    require_agent: Callable[[UUID], UUID],
    *,
    agent: UUID,
    body: bytes,
) -> JSONAnswer:
    query = _CommandsQuery.model_validate_json(body)
    if query.agent != agent:
        raise ValueError("operator commands targets a different Agent")
    _ = require_agent(agent)
    if commands is None:
        return _json(200, {"commands": []})
    return await asyncio.to_thread(commands.agent_response, agent, harness=agents[agent])


def wrap_scoped_commands(
    commands: HostCommands | None,
    agents: Mapping[UUID, Harness],
    base: Callable[[bytes], Awaitable[JSONAnswer]],
    *,
    resolve_external: Callable[[str], object | None] | None = None,
) -> Callable[[bytes], Awaitable[JSONAnswer]]:
    async def handle(body: bytes) -> JSONAnswer:
        try:
            call = _ScopedCommandsEnvelope.model_validate_json(body)
        except ValueError:
            return await base(body)
        if call.action != "commands":
            return await base(body)
        if call.values.get("agent") != str(call.agent):
            return _json(400, {"error": "operator request targets a different Agent"})
        if resolve_external is not None and await asyncio.to_thread(
            resolve_external, str(call.agent)
        ):
            if call.generation != 0:
                return _json(409, {"error": "external agent placement generation changed"})
            return await _local_response(commands, allow_compact=False)
        result = await base(body)
        if result[0] == 503 and commands is not None:
            return await asyncio.to_thread(
                commands.agent_response, call.agent, harness=agents.get(call.agent)
            )
        return result

    return handle


class _SdkDisableEntry(Protocol):
    @property
    def agent(self) -> UUID: ...

    @property
    def sdk_disable(self) -> tuple[str, ...]: ...


class _ExternalSlashConfig(Protocol):
    @property
    def meiva_home(self) -> Path | None: ...
    @property
    def environ(self) -> Mapping[str, str]: ...
    @property
    def sdk_disable(self) -> tuple[str, ...]: ...


async def expand_external_slash_input(
    content: str,
    kind: str,
    config: _ExternalSlashConfig,
    load_skills: SkillLoader | None = None,
) -> str:
    meiva_home = config.meiva_home
    if kind != "chat" or meiva_home is None or not content.startswith("/"):
        return content
    loader = _default_load_skills if load_skills is None else load_skills
    skills_fn = (
        tuple
        if skills_disabled(config.sdk_disable)
        else partial(loader, meiva_home, config.environ)
    )
    catalog = CommandCatalog.system(
        skills=skills_fn, home=meiva_home, read_field=_launch_reader(config.environ)
    )
    return await asyncio.to_thread(catalog.expand_for_external, content)
