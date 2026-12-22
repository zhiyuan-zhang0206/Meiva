"""A real Host process runs a real Meiva Harness child; only the chat model is scripted."""

import sys
from collections import Counter
from functools import partial
from pathlib import Path

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter

from meiva_harness.tests.fake_model import BEFORE_COMPACTION, COMPACT_SUMMARY, COMPACTED_AWAY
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
        for turn, prompt in enumerate(("Do the work", "Read your reply"), start=1):
            sent = await client.post(
                f"{base}/inbox", json={"operation_key": user_key(prompt), "content": prompt}
            )
            assert sent.status_code == 200, sent.text
            rows = _rows(await get_when(client, timeline, partial(_projected, replies=turn)))
            _assert_one_row_per_step(rows, turn)
        outputs = [str(row["payload"]) for row in rows if row["kind"] == "tool_call_output"]
        assert "worked 42" in outputs[0]
        assert "Handed to the delegator" in outputs[1]


@pytest.mark.parametrize("model", ["make_self_compacting_model", "make_auto_compacted_model"])
async def test_a_compaction_adds_its_summary_and_keeps_the_history_it_replaced(
    tmp_path: Path, model: str
) -> None:
    home = tmp_path.resolve()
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
        for turn, prompt in enumerate((COMPACTED_AWAY, "Work", "Go on"), start=1):
            sent = await client.post(
                f"{base}/inbox", json={"operation_key": user_key(prompt), "content": prompt}
            )
            assert sent.status_code == 200, sent.text
            turns.append(_rows(await get_when(client, timeline, partial(_projected, replies=turn))))
    before, compacted, after = turns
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
    (summary,) = [row for row in after if row["note_type"] == "compact_summary"]
    assert COMPACT_SUMMARY in str(summary["payload"])
    assert len({str(row["item_id"]) for row in after}) == len(after)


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
