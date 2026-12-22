"""A real Host process runs a real Meiva Harness child; only the chat model is scripted."""

import asyncio
import sys
from collections import Counter
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from functools import partial
from pathlib import Path

import httpx
import psutil
import pytest
from pydantic import JsonValue, TypeAdapter

from meiva_harness.tests.fake_model import (
    BEFORE_COMPACTION,
    COMPACT_SUMMARY,
    COMPACTED_AWAY,
    KILLED_MARK,
    KILLED_STEP,
    PARALLEL_GO,
    PARALLEL_STEPS,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.peer_contract.trust import AgentNumbering
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    configure_node,
    get_when,
    lease_fixture_ports,
    read_node_document,
    save_node_config,
    serve_fixture,
    start_host,
    user_key,
)

_OBJECT = TypeAdapter(dict[str, JsonValue])
_ROWS = TypeAdapter(list[dict[str, JsonValue]])
_MODEL = "claude-haiku-4-5-20251001"
_STEPS = ("reasoning", "tool_call", "tool_call_output", "assistant_message")
# The Host starts this in place of `meiva-harness`; it names the scripted model in the launch
# spec and becomes the real executable.
_SCRIPTED_HARNESS = """#!{python}
import json, os, sys
if sys.argv[1] == "session":
    path = sys.argv[sys.argv.index("--spec") + 1]
    with open(path) as source:
        spec = json.load(source)
    with open(path, "w") as target:
        json.dump(spec | {{"llm_override": {model!r}}}, target)
os.execv({harness!r}, [{harness!r}, *sys.argv[1:]])
"""


def _configure_meiva(
    home: Path, port: int, model: str, credential: str = "ANTHROPIC_API_KEY"
) -> Path:
    config = configure_node(home, port, numbered=True)
    executable = home / "scripted-harness"
    _ = executable.write_text(
        _SCRIPTED_HARNESS.format(
            python=sys.executable,
            model=model,
            harness=str(Path(sys.executable).with_name("meiva-harness")),
        ),
        encoding="utf-8",
    )
    executable.chmod(0o700)
    credentials = home / "credentials"
    _ = credentials.write_text(f"{credential}=fixture-model-key\n", encoding="utf-8")
    credentials.chmod(0o600)
    document = read_node_document(home, config)
    (agent,) = _ROWS.validate_python(document["agents"])
    agent.update(
        harness="meiva", model=_MODEL, meiva_harness={"thread_id": 42, "delivery": "prefix"}
    )
    document.update(
        agents=[agent],
        meiva_harness_executable=str(executable),
        credentials_file=credentials.name,
        enable_sdk=True,
        agent_numbering=AgentNumbering("a" * 64, 100, (("mini", 0),)).wire_fields(),
    )
    save_node_config(home, config, document)
    return config


class _OpenPage:
    """A page that read the timeline once and has followed its stream since, as the web app does."""

    def __init__(self, base: str) -> None:
        self._base = base
        self.rows: dict[str, dict[str, JsonValue]] = {}
        self.rev = 0
        self.runs: list[tuple[JsonValue, bool]] = []

    def _apply(self, frame: dict[str, JsonValue]) -> None:
        if frame["type"] == "run_state":
            self.runs.append((frame["run_status"], frame["active_turn_id"] is not None))
        elif frame["type"] == "item_upsert":
            row = _OBJECT.validate_python(frame["item"])
            self.rows[str(row["item_id"])] = row
            self.rev = max(self.rev, int(str(row["rev"])))

    async def _read_stream(self, client: httpx.AsyncClient) -> None:
        async with client.stream("GET", f"{self._base}/stream?after_rev={self.rev}") as stream:
            if stream.status_code != 200:
                return
            async for line in stream.aiter_lines():
                if line.startswith("data: "):
                    self._apply(_OBJECT.validate_json(line.removeprefix("data: ")))

    async def _follow(self, client: httpx.AsyncClient) -> None:
        while True:
            with suppress(httpx.HTTPError):
                await self._read_stream(client)
            await asyncio.sleep(0.1)

    def matches(self, response: httpx.Response) -> bool:
        """Whether the page shows what a page opened now would."""
        shown = sorted(self.rows.values(), key=lambda row: int(str(row["seq"])))
        return shown == _rows(response)

    @asynccontextmanager
    async def open(self, client: httpx.AsyncClient) -> AsyncGenerator[None]:
        follower = asyncio.create_task(self._follow(client))
        try:
            yield
        finally:
            _ = follower.cancel()
            with suppress(asyncio.CancelledError):
                await follower


def _rows(response: httpx.Response) -> list[dict[str, JsonValue]]:
    return _ROWS.validate_python(_OBJECT.validate_json(response.content)["items"])


def _projected(response: httpx.Response, replies: int) -> bool:
    """Idle, and the record has completed the turn: only the record names the harness turn."""
    if response.status_code != 200:
        return False
    rows = _rows(response)
    replied = (row["meta"] for row in rows if row["kind"] == "assistant_message")
    done = [meta for meta in replied if isinstance(meta, dict) and meta.get("provider_turn_id")]
    return _OBJECT.validate_json(response.content)["run_status"] == "idle" and len(done) >= replies


def _assert_one_row_per_step(rows: list[dict[str, JsonValue]], turns: int) -> None:
    kinds = [row["kind"] for row in rows if row["kind"] in _STEPS]
    assert kinds == list(_STEPS) * turns
    assert rows[-1]["kind"] == "assistant_message"
    notes = Counter(row["payload"] for row in rows if row["kind"] == "system_note")
    assert notes and set(notes.values()) == {1}


def _span(row: dict[str, JsonValue]) -> tuple[datetime, datetime]:
    return datetime.fromisoformat(str(row["started_at"])), datetime.fromisoformat(
        str(row["ended_at"])
    )


def _assert_final_steps(rows: list[dict[str, JsonValue]]) -> None:
    """Each call shows its code and the time it took to write; its output, the time it ran."""
    calls = [row for row in rows if row["kind"] == "tool_call"]
    outputs = [row for row in rows if row["kind"] == "tool_call_output"]
    assert calls and len(calls) == len(outputs)
    for call, output in zip(calls, outputs, strict=True):
        assert (call["status"], output["status"]) == ("completed", "completed")
        assert not str(call["payload"]).startswith("{")
        (written_from, written), (ran_from, ran) = _span(call), _span(output)
        assert written_from <= written <= ran_from < ran


async def test_each_step_has_one_row_and_a_peer_reads_the_hidden_reply(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    port, browser_port = lease_fixture_ports(2)
    config = _configure_meiva(home, port, "meiva_harness.tests.fake_model:make_working_model")
    base = f"http://127.0.0.1:{browser_port}/api/agents/{AGENT}"
    timeline = f"{base}/timeline?limit=256"
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=browser_port)
        ),
        httpx.AsyncClient(
            trust_env=False, timeout=10, headers={"Authorization": f"Bearer {HOST_TOKEN}"}
        ) as client,
    ):
        _ = await get_when(client, timeline, lambda response: response.status_code == 200)
        rows: list[dict[str, JsonValue]] = []
        page = _OpenPage(base)
        async with page.open(client):
            for turn, prompt in enumerate(("Do the work", "Read your reply"), start=1):
                sent = await client.post(
                    f"{base}/inbox", json={"operation_key": user_key(prompt), "content": prompt}
                )
                assert sent.status_code == 200, sent.text
                rows = _rows(await get_when(client, timeline, partial(_projected, replies=turn)))
                _assert_one_row_per_step(rows, turn)
                _ = await get_when(client, timeline, page.matches)
                assert page.runs == [("idle", False), *[("running", True), ("idle", False)] * turn]
        _assert_final_steps(rows)
        outputs = [str(row["payload"]) for row in rows if row["kind"] == "tool_call_output"]
        assert "worked 42" in outputs[0]
        assert "Handed to the delegator" in outputs[1]


def _assert_compacted_step(rows: list[dict[str, JsonValue]], sdk_calls: JsonValue) -> None:
    """The compaction removed the messages of the only step, so no record names it."""
    _assert_final_steps(rows)
    (call,) = [row for row in rows if row["kind"] == "tool_call"]
    assert _OBJECT.validate_python(call["meta"])["sdk_calls"] == sdk_calls


async def _rows_after_each_turn(
    home: Path, model: str, prompts: tuple[str, ...]
) -> list[list[dict[str, JsonValue]]]:
    port, browser_port = lease_fixture_ports(2)
    config = _configure_meiva(home, port, f"meiva_harness.tests.fake_model:{model}")
    base = f"http://127.0.0.1:{browser_port}/api/agents/{AGENT}"
    timeline = f"{base}/timeline?limit=256"
    turns: list[list[dict[str, JsonValue]]] = []
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=browser_port)
        ),
        httpx.AsyncClient(
            trust_env=False, timeout=10, headers={"Authorization": f"Bearer {HOST_TOKEN}"}
        ) as client,
    ):
        _ = await get_when(client, timeline, lambda response: response.status_code == 200)
        for turn, prompt in enumerate(prompts, start=1):
            sent = await client.post(
                f"{base}/inbox", json={"operation_key": user_key(prompt), "content": prompt}
            )
            assert sent.status_code == 200, sent.text
            turns.append(_rows(await get_when(client, timeline, partial(_projected, replies=turn))))
    return turns


@pytest.mark.parametrize(
    ("model", "sdk_calls"),
    [
        ("make_self_compacting_model", [{"method": "self.compact", "count": 1}]),
        ("make_auto_compacted_model", []),
    ],
)
async def test_a_compaction_adds_its_summary_and_keeps_the_history_it_replaced(
    tmp_path: Path, model: str, sdk_calls: JsonValue
) -> None:
    before, compacted, after = await _rows_after_each_turn(
        tmp_path.resolve(), model, (COMPACTED_AWAY, "Work", "Go on")
    )
    assert [row["payload"] for row in before if row["kind"] != "system_note"] == [
        COMPACTED_AWAY,
        BEFORE_COMPACTION,
    ]
    # Every row shown before a turn stays, unchanged and in place, once that turn has ended.
    assert compacted[: len(before)] == before
    assert after[: len(compacted)] == compacted
    steps = [
        row["note_type"] or row["kind"]
        for row in after[len(before) :]
        if row["note_type"] != "platform_notice"
    ]
    assert steps == [
        "user_message",
        "tool_call",
        "tool_call_output",
        "compact_summary",
        "assistant_message",
        "user_message",
        "assistant_message",
    ]
    _assert_compacted_step(after, sdk_calls)
    (summary,) = [row for row in after if row["note_type"] == "compact_summary"]
    assert COMPACT_SUMMARY in str(summary["payload"])
    assert len({str(row["item_id"]) for row in after}) == len(after)


def _kill_with_children(pid: int) -> None:
    host = psutil.Process(pid)
    for process in (host, *host.children(recursive=True)):
        with suppress(psutil.NoSuchProcess):
            process.kill()


async def test_a_step_that_a_kill_cut_off_is_closed_when_the_host_returns(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    port, browser_port = lease_fixture_ports(2)
    config = _configure_meiva(home, port, "meiva_harness.tests.fake_model:make_killed_step_model")
    base = f"http://127.0.0.1:{browser_port}/api/agents/{AGENT}"
    timeline = f"{base}/timeline?limit=256"
    start = partial(start_host, home, config, browser_port=browser_port)

    def run_statuses(response: httpx.Response) -> list[JsonValue]:
        if response.status_code != 200:
            return []
        return [row["status"] for row in _rows(response) if row["kind"] == "tool_call_output"]

    page = _OpenPage(base)
    async with (
        httpx.AsyncClient(
            trust_env=False, timeout=10, headers={"Authorization": f"Bearer {HOST_TOKEN}"}
        ) as client,
        page.open(client),
    ):
        async with serve_fixture(home, "host.log", start) as host:
            _ = await get_when(client, timeline, lambda response: response.status_code == 200)
            sent = await client.post(
                f"{base}/inbox", json={"operation_key": user_key("Work"), "content": "Work"}
            )
            assert sent.status_code == 200, sent.text
            _ = await get_when(
                client,
                timeline,
                lambda page: run_statuses(page) == ["streaming"] and any(home.rglob(KILLED_MARK)),
            )
            assert page.runs[-1] == ("running", True)
            _kill_with_children(host.pid)
            _ = await host.wait()
        async with serve_fixture(home, "host-again.log", start):
            closed = await get_when(
                client, timeline, lambda page: run_statuses(page) == ["interrupted"]
            )
            _ = await get_when(client, timeline, page.matches)
            assert page.runs[-1] == ("idle", False)
            assert not [row for row in _rows(closed) if row["status"] == "streaming"]
            call, run = [row for row in _rows(closed) if str(row["kind"]).startswith("tool_call")]
            assert (call["payload"], call["status"]) == (KILLED_STEP, "completed")
            assert (run["payload"], run["ended_at"]) == ("", None)
            sent = await client.post(
                f"{base}/inbox", json={"operation_key": user_key("Go on"), "content": "Go on"}
            )
            assert sent.status_code == 200, sent.text
            after = await get_when(client, timeline, partial(_projected, replies=1))
            assert run_statuses(after) == ["interrupted", "completed"]


async def test_a_missing_model_credential_is_named_at_creation_and_in_the_timeline(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    port, browser_port = lease_fixture_ports(2)
    config = _configure_meiva(
        home, port, "meiva_harness.tests.fake_model:make_model", credential="GEMINI_API_KEY"
    )
    site = f"http://127.0.0.1:{browser_port}"
    base = f"{site}/api/agents/{AGENT}"
    timeline = f"{base}/timeline?limit=256"
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=browser_port)
        ),
        httpx.AsyncClient(
            trust_env=False, timeout=20, headers={"Authorization": f"Bearer {HOST_TOKEN}"}
        ) as client,
    ):
        _ = await get_when(client, timeline, lambda response: response.status_code == 200)
        refused = await client.post(
            f"{site}/api/agents",
            json={
                "machine": "mini",
                "harness": "meiva",
                "model": "deepseek-flash",
                "reasoning_effort": "high",
                "label": "No key",
            },
        )
        assert refused.status_code == 400, refused.text
        assert "no DEEPSEEK_API_KEY, which model deepseek-flash needs" in refused.text

        sent = await client.post(
            f"{base}/inbox", json={"operation_key": user_key("hello"), "content": "hello"}
        )
        assert sent.status_code == 200, sent.text
        answer = await get_when(
            client,
            timeline,
            lambda response: any(row["kind"] == "system_note" for row in _rows(response)),
        )
        (message, note) = _rows(answer)
        assert message["kind"] == "user_message"
        assert (note["status"], note["source"]) == ("failed", "status:failed")
        assert f"missing model credential ANTHROPIC_API_KEY for {_MODEL}" in str(note["payload"])
        assert "fixture-model-key" not in answer.text + refused.text


async def test_a_running_output_follows_its_own_call_and_stays_there(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    port, browser_port = lease_fixture_ports(2)
    config = _configure_meiva(home, port, "meiva_harness.tests.fake_model:make_parallel_model")
    base = f"http://127.0.0.1:{browser_port}/api/agents/{AGENT}"
    timeline = f"{base}/timeline?limit=256"

    def steps(response: httpx.Response) -> list[dict[str, JsonValue]]:
        rows = _rows(response) if response.status_code == 200 else []
        return [row for row in rows if str(row["kind"]).startswith("tool_call")]

    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=browser_port)
        ),
        httpx.AsyncClient(
            trust_env=False, timeout=10, headers={"Authorization": f"Bearer {HOST_TOKEN}"}
        ) as client,
    ):
        _ = await get_when(client, timeline, lambda response: response.status_code == 200)
        sent = await client.post(
            f"{base}/inbox", json={"operation_key": user_key("Work"), "content": "Work"}
        )
        assert sent.status_code == 200, sent.text
        running = steps(await get_when(client, timeline, lambda page: len(steps(page)) == 4))
        one, two = PARALLEL_STEPS
        assert [row["payload"] for row in running] == [one, "", two, ""]
        assert [row["status"] for row in running] == ["completed", "streaming"] * 2
        assert running[1]["started_at"] == running[0]["ended_at"]
        _ = (home / "workspace" / PARALLEL_GO).write_text("")
        final = steps(await get_when(client, timeline, partial(_projected, replies=1)))
    assert [row["item_id"] for row in final] == [row["item_id"] for row in running]
    assert "one done" in str(final[1]["payload"]) and "two done" in str(final[3]["payload"])
    assert all(row["status"] == "completed" for row in final)
