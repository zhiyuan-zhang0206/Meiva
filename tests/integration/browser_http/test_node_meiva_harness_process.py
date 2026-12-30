"""A real Host process runs a real Meiva Harness child; only the chat model is scripted."""

import asyncio
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, closing, suppress
from datetime import datetime
from functools import partial
from pathlib import Path

import httpx
import psutil
import pytest
from pydantic import JsonValue, TypeAdapter

from base.paths import agent_workspace_path, harness_root
from meiva_harness.tests.fake_model import (
    BEFORE_COMPACTION,
    COMPACT_SUMMARY,
    COMPACTED_AWAY,
    KILLED_MARK,
    PARALLEL_GO,
    PARALLEL_STEPS,
)
from meiva_harness.tests.prefix_checking_api import Say, prefix_checking_api
from mmhr.deploy_tools.composition.tests.watched_host import SLOW_OPENS
from mmhr.domain.peer_contract.tests.ids import AGENT
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    WAIT_S,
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
# The Host starts this in place of `meiva-harness`; it notes the command, names the scripted model
# in the launch spec and becomes the real executable.
_SCRIPTED_HARNESS = """#!{python}
import json, os, sys
with open(__file__ + ".commands", "a") as commands:
    commands.write(sys.argv[1] + "\\n")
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
    )
    save_node_config(home, config, document)
    return config


def _harness_commands(home: Path) -> list[str]:
    return (home / "scripted-harness.commands").read_text(encoding="utf-8").splitlines()


class _OpenPage:
    """A page that read the timeline once and has followed its stream since, as the web app does."""

    def __init__(self, base: str) -> None:
        self._base = base
        self.rows: dict[str, dict[str, JsonValue]] = {}
        self.previews: dict[str, dict[str, JsonValue]] = {}
        self.rev = 0
        self.runs: list[tuple[JsonValue, bool]] = []

    def _apply(self, frame: dict[str, JsonValue]) -> None:
        if frame["type"] == "run_state":
            # A second frame of the same run says when its turn began, once that is known.
            run = (frame["run_status"], frame["active_turn_id"] is not None)
            if self.runs[-1:] != [run]:
                self.runs.append(run)
            self.previews = {
                key: row
                for key, row in self.previews.items()
                if row["turn_id"] == frame["active_turn_id"]
            }
        elif frame["type"] == "item_upsert":
            self._upsert(_OBJECT.validate_python(frame["item"]))

    def _upsert(self, row: dict[str, JsonValue]) -> None:
        item_id = str(row["item_id"])
        if not item_id.startswith("preview:"):
            self.rows[item_id] = row
            self.rev = max(self.rev, int(str(row["rev"])))
        elif row["body_state"] == "unavailable":
            self.previews = {
                key: item
                for key, item in self.previews.items()
                if item["turn_id"] != row["turn_id"]
            }
        else:
            self.previews[item_id] = row

    def tool_previews(self) -> list[dict[str, JsonValue]]:
        return sorted(
            [row for row in self.previews.values() if str(row["kind"]).startswith("tool_call")],
            key=lambda row: int(str(row["seq"])),
        )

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
        """Whether the page shows what a page opened now would. The end of a turn reaches it after
        the rows of the turn."""
        if not response.is_success:
            return False
        shown = sorted(self.rows.values(), key=lambda row: int(str(row["seq"])))
        status = _OBJECT.validate_json(response.content)["run_status"]
        return (
            shown == _rows(response)
            and [run for run, _ in self.runs[-1:]] == [status]
            and (status == "running" or not self.previews)
        )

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
    """Idle, and the record has completed the turn. A live row can be completed too, and it names the
    provider's turn, but its `turn_id` is the Host's own; only the record's row carries the turn's
    projected key."""
    if response.status_code != 200:
        return False
    done = {
        str(row["turn_id"])
        for row in _rows(response)
        if row["kind"] == "assistant_message" and str(row["turn_id"]).startswith("meiva:")
    }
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
        "reasoning",
        "assistant_message",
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


def _suspend_children(pid: int) -> list[psutil.Process]:
    """Suspended, a harness cannot end by itself when it loses its Host."""
    children = psutil.Process(pid).children(recursive=True)
    for process in children:
        process.suspend()
    return children


def _running(processes: list[psutil.Process]) -> list[psutil.Process]:
    return [process for process in processes if process.is_running()]


async def test_a_preview_cut_off_by_a_kill_is_discarded_when_the_host_returns(
    tmp_path: Path,
) -> None:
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
                lambda reply: (
                    reply.is_success
                    and any(row["status"] == "streaming" for row in page.tool_previews())
                    and any(home.rglob(KILLED_MARK))
                ),
            )
            assert page.runs[-1] == ("running", True)
            assert run_statuses(await client.get(timeline)) == []
            preview_ids = frozenset(page.previews)
            harness = _suspend_children(host.pid)
            host.kill()
            _ = await host.wait()
            assert _running(harness) == harness != []
            shown, ran = len(page.runs), len(_harness_commands(home))
        async with serve_fixture(home, "host-again.log", start):
            _ = await get_when(
                client,
                timeline,
                lambda reply: (
                    _harness_commands(home)[ran : ran + 1] == ["--records"] and page.matches(reply)
                ),
            )
            assert _running(harness) == []
            # The note about the stop may already have started the next turn.
            assert page.runs[shown] == ("idle", False)
            _assert_cleared_preview(page, preview_ids)
            sent = await client.post(
                f"{base}/inbox", json={"operation_key": user_key("Go on"), "content": "Go on"}
            )
            assert sent.status_code == 200, sent.text
            after = await get_when(client, timeline, partial(_projected, replies=1))
            assert run_statuses(after) == ["completed"]


def _assert_cleared_preview(page: _OpenPage, preview_ids: frozenset[str]) -> None:
    assert preview_ids.isdisjoint(page.previews)
    tool_rows = [row for row in page.rows.values() if str(row["kind"]).startswith("tool_call")]
    assert all(row["status"] != "interrupted" for row in tool_rows)


def _agent_db(home: Path) -> Path:
    return home / "state" / "agents" / str(AGENT) / "agent.db"


def _ledger(home: Path) -> list[tuple[int, int]]:
    """Input and output tokens of each booked call, in the order the calls were made."""
    with closing(sqlite3.connect(f"file:{_agent_db(home)}?mode=ro", uri=True)) as conn:
        return conn.execute(
            "SELECT tokens_in, tokens_out FROM host_llm_usage_ledger ORDER BY occurred_at"
        ).fetchall()


# meiva:note
# The scripted model reports one input token per call, and more than any window holds for the call
# that brings the automatic compaction on. An Agent that compacts itself writes its own summary, so
# only the automatic compaction makes a call for it.
@pytest.mark.parametrize(
    ("model", "calls"),
    [
        ("make_self_compacting_model", [(1, 1)] * 4),
        ("make_auto_compacted_model", [(1, 1), (100_000_000, 1), (1, 1), (1, 1), (1, 1)]),
    ],
)
async def test_every_model_call_around_a_compaction_is_booked_once(
    tmp_path: Path, model: str, calls: list[tuple[int, int]]
) -> None:
    home = tmp_path.resolve()
    port, browser_port = lease_fixture_ports(2)
    config = _configure_meiva(home, port, f"meiva_harness.tests.fake_model:{model}")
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
        for turn, prompt in enumerate((COMPACTED_AWAY, "Work", "Go on"), start=1):
            sent = await client.post(
                f"{base}/inbox", json={"operation_key": user_key(prompt), "content": prompt}
            )
            assert sent.status_code == 200, sent.text
            _ = await get_when(client, timeline, partial(_projected, replies=turn))
        assert _ledger(home) == calls

    # A clean cold Host books the journal even when every turn is already settled.
    with closing(sqlite3.connect(_agent_db(home))) as conn, conn:
        _ = conn.execute("DELETE FROM host_llm_usage_ledger")
    ran = len(_harness_commands(home))
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=browser_port)
        ),
        httpx.AsyncClient(
            trust_env=False, timeout=10, headers={"Authorization": f"Bearer {HOST_TOKEN}"}
        ) as client,
    ):
        _ = await get_when(client, timeline, lambda response: response.status_code == 200)
        async with asyncio.timeout(WAIT_S):
            while len(_ledger(home)) < len(calls):
                await asyncio.sleep(0.05)
        assert _ledger(home) == calls
        assert _harness_commands(home)[ran] == "--records"
        sent = await client.post(
            f"{base}/inbox", json={"operation_key": user_key("More"), "content": "More"}
        )
        assert sent.status_code == 200, sent.text
        _ = await get_when(client, timeline, partial(_projected, replies=4))
        async with asyncio.timeout(WAIT_S):
            while len(_ledger(home)) < len(calls) + 1:
                await asyncio.sleep(0.05)
    assert _ledger(home) == [*calls, (1, 1)]


# Runs the real command, with the DeepSeek endpoint moved to this machine.
_LOCAL_DEEPSEEK_HARNESS = """#!{python}
import sys
from meiva_harness.cli import main
from meiva_harness.lm.providers.deepseek import chat
chat.DEEPSEEK_ANTHROPIC_API_BASE = {url!r}
sys.exit(main())
"""


async def test_the_calls_understand_makes_are_booked_for_the_agent_that_asked(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    port, browser_port = lease_fixture_ports(2)
    config = _configure_meiva(home, port, "meiva_harness.tests.fake_model:make_understanding_model")
    with (home / "credentials").open("a", encoding="utf-8") as credentials:
        _ = credentials.write("DEEPSEEK_API_KEY=fixture-deepseek-key\n")
    # The SDK reads the credentials file its Host names in `host.json`.
    _ = (home / "host.json").write_bytes(config.read_bytes())
    one_shot = harness_root(home) / "current" / "bin" / "meiva-harness"
    one_shot.parent.mkdir(parents=True)
    base = f"http://127.0.0.1:{browser_port}/api/agents/{AGENT}"
    timeline = f"{base}/timeline?limit=256"
    with prefix_checking_api([Say("first", 30), Say("second", 30)]) as deepseek:
        _ = one_shot.write_text(
            _LOCAL_DEEPSEEK_HARNESS.format(python=sys.executable, url=deepseek.url),
            encoding="utf-8",
        )
        one_shot.chmod(0o700)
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
                f"{base}/inbox", json={"operation_key": user_key("Ask"), "content": "Ask"}
            )
            assert sent.status_code == 200, sent.text
            rows = _rows(await get_when(client, timeline, partial(_projected, replies=1)))
    (output,) = [str(row["payload"]) for row in rows if row["kind"] == "tool_call_output"]
    assert "first" in output and "second" in output, output
    assert _ledger(home) == [(1, 1), (30, 1), (30, 1), (1, 1)]


async def test_a_rejected_key_is_named_in_the_timeline_and_the_turn_does_not_run_again(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    port, browser_port = lease_fixture_ports(2)
    config = _configure_meiva(home, port, "meiva_harness.tests.fake_model:make_refused_model")
    base = f"http://127.0.0.1:{browser_port}/api/agents/{AGENT}"
    timeline = f"{base}/timeline?limit=256"
    start = partial(start_host, home, config, browser_port=browser_port)

    def failures(page: httpx.Response) -> list[dict[str, JsonValue]]:
        if page.status_code != 200:
            return []
        return [row for row in _rows(page) if row["status"] == "failed" and row["source"]]

    def notes(page: httpx.Response) -> list[JsonValue]:
        return [row["source"] for row in failures(page) if row["kind"] == "system_note"]

    async with httpx.AsyncClient(
        trust_env=False, timeout=10, headers={"Authorization": f"Bearer {HOST_TOKEN}"}
    ) as client:
        async with serve_fixture(home, "host.log", start):
            _ = await get_when(client, timeline, lambda page: page.status_code == 200)
            for turn, prompt in enumerate(("Hello", "Hello again"), start=1):
                sent = await client.post(
                    f"{base}/inbox", json={"operation_key": user_key(prompt), "content": prompt}
                )
                assert sent.status_code == 200, sent.text
                page = await get_when(
                    client, timeline, lambda page, turn=turn: len(notes(page)) >= turn
                )
                assert notes(page) == ["status:failed"] * turn
        async with serve_fixture(home, "host-again.log", start):
            page = await get_when(client, timeline, lambda page: page.status_code == 200)
            # Nothing ran again, and the restart adds no line about the failed turns.
            assert notes(page) == ["status:failed"] * 2
            assert [row["payload"] for row in _rows(page) if row["kind"] == "user_message"] == [
                "Hello",
                "Hello again",
            ]
    text = str([row for row in failures(page) if row["kind"] == "system_note"][-1]["payload"])
    assert "Anthropic refused the request (HTTP 401): the API key is not valid" in text
    assert "ANTHROPIC_API_KEY" in text and "****" not in page.text
    assert "without a clean stop" not in page.text and "harness session ended" not in page.text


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


async def test_running_outputs_follow_all_calls_of_their_message_and_stay_there(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    port, browser_port = lease_fixture_ports(2)
    config = _configure_meiva(home, port, "meiva_harness.tests.fake_model:make_parallel_model")
    base = f"http://127.0.0.1:{browser_port}/api/agents/{AGENT}"
    timeline = f"{base}/timeline?limit=256"

    def steps(response: httpx.Response) -> list[dict[str, JsonValue]]:
        rows = _rows(response) if response.status_code == 200 else []
        return [row for row in rows if str(row["kind"]).startswith("tool_call")]

    viewer = _OpenPage(base)
    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=browser_port)
        ),
        httpx.AsyncClient(
            trust_env=False, timeout=10, headers={"Authorization": f"Bearer {HOST_TOKEN}"}
        ) as client,
        viewer.open(client),
    ):
        _ = await get_when(client, timeline, lambda response: response.status_code == 200)
        sent = await client.post(
            f"{base}/inbox", json={"operation_key": user_key("Work"), "content": "Work"}
        )
        assert sent.status_code == 200, sent.text
        running_page = await get_when(
            client, timeline, lambda reply: reply.is_success and len(viewer.tool_previews()) == 4
        )
        assert not steps(running_page)
        running = viewer.tool_previews()
        one, two = PARALLEL_STEPS
        assert [row["payload"] for row in running] == [one, two, "", ""]
        assert [row["status"] for row in running] == ["completed"] * 2 + ["streaming"] * 2
        assert running[2]["started_at"] == running[0]["ended_at"]
        _ = (agent_workspace_path(home, AGENT) / PARALLEL_GO).write_text("")
        final = steps(await get_when(client, timeline, partial(_projected, replies=1)))
    assert all(
        str(preview["item_id"]).endswith(f":{row['item_id']}")
        for preview, row in zip(running, final, strict=True)
    )
    assert "one done" in str(final[2]["payload"]) and "two done" in str(final[3]["payload"])
    calls = [row["item_id"] for row in final[:2]]
    assert [row["parent_item_id"] for row in running[2:]] == [row["item_id"] for row in running[:2]]
    assert [row["parent_item_id"] for row in final[2:]] == calls
    assert all(row["status"] == "completed" for row in final)


async def test_messages_wait_for_a_harness_that_cannot_start(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    port, browser_port = lease_fixture_ports(2)
    config = _configure_meiva(home, port, "meiva_harness.tests.fake_model:make_working_model")
    executable = home / "scripted-harness"
    working = executable.read_text(encoding="utf-8")
    _ = executable.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    base = f"http://127.0.0.1:{browser_port}/api/agents/{AGENT}"
    timeline = f"{base}/timeline?limit=256"

    def failures(page: httpx.Response) -> list[str]:
        if page.status_code != 200:
            return []
        return [str(row["payload"]) for row in _rows(page) if row["source"] == "status:failed"]

    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=browser_port)
        ),
        httpx.AsyncClient(
            trust_env=False, timeout=10, headers={"Authorization": f"Bearer {HOST_TOKEN}"}
        ) as client,
    ):
        _ = await get_when(client, timeline, lambda page: page.status_code == 200)

        async def send(prompt: str) -> None:
            sent = await client.post(
                f"{base}/inbox", json={"operation_key": user_key(prompt), "content": prompt}
            )
            assert sent.status_code == 200, sent.text

        await send("Do the work")
        page = await get_when(client, timeline, lambda page: bool(failures(page)))
        [failure] = failures(page)
        assert "(meiva) could not start (exit code 3)" in failure
        _ = executable.write_text(working, encoding="utf-8")
        await send("And this")
        page = await get_when(client, timeline, partial(_projected, replies=1))
        assert failures(page) == [failure]
        users = [row for row in _rows(page) if row["kind"] == "user_message"]
        assert [(row["payload"], row["status"]) for row in users] == [
            ("Do the work", "completed"),
            ("And this", "completed"),
        ]


async def test_the_host_answers_at_once_while_every_database_open_takes_two_seconds(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    port, browser_port = lease_fixture_ports(2)
    config = _configure_meiva(home, port, "meiva_harness.tests.fake_model:make_working_model")
    base = f"http://127.0.0.1:{browser_port}/api/agents/{AGENT}"
    timeline = f"{base}/timeline?limit=256"
    waits: list[float] = []

    async def ask_for_health(client: httpx.AsyncClient) -> None:
        while True:
            asked = time.monotonic()
            answer = await client.get(f"http://127.0.0.1:{browser_port}/healthz")
            assert answer.status_code == 200
            waits.append(time.monotonic() - asked)
            await asyncio.sleep(0.05)

    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=browser_port)
        ),
        httpx.AsyncClient(
            trust_env=False, timeout=30, headers={"Authorization": f"Bearer {HOST_TOKEN}"}
        ) as client,
    ):
        _ = await get_when(client, timeline, lambda response: response.status_code == 200)
        slow = home / SLOW_OPENS
        _ = slow.write_text("2", encoding="utf-8")
        health = asyncio.create_task(ask_for_health(client))
        # About ten opens, one after another, and it may wait for those of other writers.
        sent = await client.post(
            f"{base}/inbox",
            json={"operation_key": user_key("Do the work"), "content": "Do it"},
            timeout=120,
        )
        assert sent.status_code == 200, sent.text
        # The lane reads the message, admits it and records that it hands it over.
        await asyncio.sleep(12)
        assert not health.done()
        _ = health.cancel()
        slow.unlink()
        _ = await get_when(client, timeline, partial(_projected, replies=1))
    assert max(waits) < 1, sorted(waits)[-5:]
