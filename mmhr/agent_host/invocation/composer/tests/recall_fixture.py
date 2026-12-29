from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path

import httpx

from base.api_contracts.host.capabilities.host_capability_wire import MemoryHit
from base.api_contracts.host.capabilities.memory_search import MemoryContextBlock
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from meiva.support.packages.skills.tests.homes import start_without_builtins


async def no_hits(
    query: str,
    *,
    k: int,
    exclude: tuple[str, ...],
    context_blocks: tuple[MemoryContextBlock, ...],
    deadline_s: float,
) -> tuple[MemoryHit, ...]:
    del query, k, exclude, context_blocks, deadline_s
    return ()


def write_credentials(root: Path) -> Path:
    path = root / "credentials"
    _ = path.write_text("GEMINI_API_KEY=fixture-key\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def write_skill(meiva_home: Path, name: str) -> None:
    folder = start_without_builtins(meiva_home) / name
    folder.mkdir(parents=True)
    _ = (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Fixture playbook {name}\n---\n# Body of {name}\n",
        encoding="utf-8",
    )


class DecisionServer:
    """Answers each Decisions request with `score(question text)` and keeps the requests."""

    def __init__(self, score: Callable[[str], float], *, status: int = 200) -> None:
        self.states: list[str] = []
        self.questions: list[tuple[str, ...]] = []
        self.status = status
        self.score = score
        self.transport = httpx.MockTransport(self._respond)

    def _respond(self, request: httpx.Request) -> httpx.Response:
        body = object_of(json.loads, request.content)
        assert is_object_dict(body)
        state, questions = body["input"], body["questions"]
        assert is_object_list(state) and is_object_dict(state[0]) and is_object_dict(questions)
        texts = {key: _instructions(value) for key, value in questions.items()}
        self.states.append(str(state[0]["text"]))
        self.questions.append(tuple(texts.values()))
        if self.status != 200:
            return httpx.Response(self.status)
        return httpx.Response(
            200, json={"answers": self._answers(texts), "usage": {"total_input_tokens": 10}}
        )

    def _answers(self, texts: Mapping[str, str]) -> dict[str, dict[str, object]]:
        return {key: {"type": "noul", "noul": self.score(text)} for key, text in texts.items()}


def _instructions(question: object) -> str:
    assert is_object_dict(question)
    return str(question["instructions"])
