from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue

from base.agents.prompt.profile import display_path
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.host.env.agent_slices import agent_default_reader
from base.packages.composer_commands import CommandCatalog
from base.packages.skills.indexing import names_under
from base.packages.skills.tree import Skill
from mmhr.browser_http.contracts.commands import CommandItem, CommandsResponse

_log = logging.getLogger(__name__)

type JSONAnswer = tuple[int, bytes, str]
# The skills under a Meiva home, each folder written for an agent by the given function.
type SkillLoader = Callable[[Path, Callable[[Path], str]], Sequence[Skill]]


class _ScopedCommandsEnvelope(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=False)
    action: str
    agent: UUID
    values: dict[str, JsonValue]


def _json(status: int, payload: dict[str, object]) -> JSONAnswer:
    return status, json.dumps(payload).encode(), "application/json"


def _default_load_skills(home: Path, show: Callable[[Path], str]) -> Sequence[Skill]:
    return names_under(home, show=show, provider_roots=())


def list_host_commands(
    *,
    home: Path,
    load_skills: SkillLoader = _default_load_skills,
) -> list[CommandItem]:
    # The list names each skill and shows no path.
    skills_fn = partial(load_skills, home, str)
    catalog = CommandCatalog.system(skills=skills_fn, home=home, read_field=agent_default_reader)
    items: list[CommandItem] = []
    for cmd in catalog.discover():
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
    load_skills: SkillLoader = _default_load_skills

    def list_items(self) -> list[CommandItem]:
        return list_host_commands(
            home=self.home,
            load_skills=self.load_skills,
        )

    def for_agent(self, *, harness: Harness | None) -> list[CommandItem]:
        _ = harness
        return self.list_items()

    def response(self) -> JSONAnswer:
        items = self.list_items()
        return _json(200, CommandsResponse(commands=items).model_dump(mode="json"))

    def agent_response(self, *, harness: Harness | None) -> JSONAnswer:
        items = self.for_agent(harness=harness)
        return _json(200, CommandsResponse(commands=items).model_dump(mode="json"))


async def _local_response(commands: HostCommands | None) -> JSONAnswer:
    if commands is None:
        return _json(200, CommandsResponse(commands=[]).model_dump(mode="json"))
    return await asyncio.to_thread(commands.response)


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
            return _json(400, {"error": "user request targets a different Agent"})
        if resolve_external is not None and await asyncio.to_thread(
            resolve_external, str(call.agent)
        ):
            return await _local_response(commands)
        result = await base(body)
        if result[0] == 503 and commands is not None:
            return await asyncio.to_thread(commands.agent_response, harness=agents.get(call.agent))
        return result

    return handle


class _ExternalSlashConfig(Protocol):
    @property
    def harness(self) -> Harness: ...
    @property
    def meiva_home(self) -> Path | None: ...
    @property
    def user_home(self) -> Path: ...
    @property
    def workspace(self) -> Path: ...


async def expand_external_slash_input(
    content: str,
    kind: InboxKind,
    config: _ExternalSlashConfig,
    load_skills: SkillLoader | None = None,
) -> str:
    meiva_home = config.meiva_home
    if kind is InboxKind.RETIRED or meiva_home is None or not content.startswith("/"):
        return content
    show = partial(display_path, home=config.user_home, harness=config.harness)
    skills = (
        partial(names_under, meiva_home, show=show, workspace=config.workspace, provider_roots=())
        if load_skills is None
        else partial(load_skills, meiva_home, show)
    )
    catalog = CommandCatalog.system(
        skills=skills,
        home=meiva_home,
        read_field=agent_default_reader,
    )
    try:
        return await asyncio.to_thread(catalog.expand_for_external, content)
    except Exception:
        # The Agent can still read what was typed, and a message that fails here holds up the rest.
        _log.warning("A slash message is delivered as typed: expanding it failed", exc_info=True)
        return content
