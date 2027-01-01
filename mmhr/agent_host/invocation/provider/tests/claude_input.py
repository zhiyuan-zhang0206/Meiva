import json
import os
import re
import subprocess
from pathlib import Path

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

_ADDED_CONTEXT_NOTES = (
    "Memory from MMHR",
    "Skill recall from MMHR",
    "Harness handoff from MMHR",
    "Predecessor letter delivered by MMHR",
    "Harness switch from MMHR",
    "Runtime switch from MMHR",
)


def fixture_inbox(sent: str, record: Path | None = None) -> tuple[str, bool]:
    lead = "<system_note>\n"
    tail = "\n</system_note>\n\n"
    guidance = "Standing context from Meiva Multi-Harness Runtime (MMHR)"
    ruled = (
        record is not None and record.is_file() and guidance in record.read_text(encoding="utf-8")
    )
    while sent.startswith(lead):
        heading = sent[len(lead) :].partition("\n")[0]
        if not heading.startswith((*_ADDED_CONTEXT_NOTES, guidance)) or tail not in sent:
            break
        ruled |= heading.startswith(guidance)
        sent = sent.partition(tail)[2]
    if sent.startswith(lead + "Notice from MMHR (reply visibility)"):
        return "visibility correction", ruled
    return re.sub(
        r"\A<system_note>\n[^\n]+\n\n(.*)\n</system_note>\Z", r"\1", sent, flags=re.S
    ), ruled


def previous_turns(record: Path) -> tuple[str | None, int]:
    parent, count = None, 0
    if not record.exists():
        return parent, count
    with record.open(encoding="utf-8") as rows:
        for line in rows:
            row = object_of(json.loads, line)
            if not is_object_dict(row):
                raise TypeError("expected JSON object")
            if row.get("type") == "assistant" and isinstance(key := row.get("uuid"), str):
                parent, count = key, count + 1
    return parent, count


def run_sdk_program(program: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - trusted fixture interpreter and fixed SDK program
        [os.environ["MEIVA_PYTHON"], "-I", "-c", program, *args],
        text=True,
        timeout=60,
        capture_output=True,
        check=False,
    )


def sdk_roundtrip(target: str) -> str:
    program = """
import json, os, socket, sys

for key in (
    "MEIVA_CLUSTER_SECRET", "MEIVA_NODE_GATEWAY_TOKEN",
    "MEIVA_DB_URL", "MEIVA_REDIS_URL",
):
    assert not os.environ.get(key), key
import meiva
from base.daemon.host_sdk import HostSDKError
assert not os.environ.get("MEIVA_DB_URL")
assert meiva.files.read("sdk-fixture.txt") == "registered workspace"
alias, _, target = sys.argv[1].partition(":")
assert meiva.self.ALIAS == 42, meiva.self.ALIAS
meiva.agents.send_message(int(alias), "hello through SDK", operation_key="fixture-sdk-send")
meiva.agents.send_message(target, "hello through SDK", operation_key="fixture-sdk-send")
try:
    meiva.agents.send_message(999, "unknown", operation_key="fixture-absent-number")
except HostSDKError as error:
    assert "unknown_alias" in str(error)
else:
    raise AssertionError("unknown number was accepted")
try:
    meiva.agents.send_message(target, "changed", operation_key="fixture-sdk-send")
except HostSDKError as error:
    assert "operation_conflict" in str(error)
else:
    raise AssertionError("changed operation key was accepted")
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
    client.connect(os.environ["MEIVA_HOST_SDK_SOCKET"])
    body = {
        "action": "send", "source": target, "target": target,
        "operation_key": "forged-source", "content": "wrong source",
    }
    client.sendall(json.dumps(body).encode() + bytes([10]))
    with client.makefile("rb") as reply:
        assert json.loads(reply.readline()) == {"result": "refused", "reason": "invalid_request"}
print(meiva.self.AGENT_ID)
"""
    result = run_sdk_program(program, target)
    return (result.stdout if result.returncode == 0 else result.stderr).strip()


def sdk_ask() -> str:
    program = """
import os
import meiva
from pathlib import Path
from base.daemon.host_sdk import HostSDKClient
from base.api_contracts.conversation.questions.ask import parse_ask_items

questions = [
    {"title": "Fixture text question", "note_suggestion": "A suggested answer"},
    {"title": "Fixture choice question", "type": "multi_select",
     "options": [{"id": "one", "label": "One"}, {"id": "two", "label": "Two"}]},
]
ids = meiva.ui.ask(questions)
client = HostSDKClient(Path(os.environ["MEIVA_HOST_SDK_SOCKET"]))
closed = client.ask(parse_ask_items([{"title": "Withdraw this"}]), operation_key="test-withdraw")
assert closed == client.ask(parse_ask_items([{"title": "Withdraw this"}]), operation_key="test-withdraw")
meiva.ui.close_question(closed[0])
meiva.ui.close_question(closed[0])
assert len(ids) == 2
print("Fixture questions created")
"""
    result = run_sdk_program(program)
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    return result.stdout.strip()


def sdk_restart(
    harness: str = "antigravity", model: str = "gemini-3.1-pro", effort: str | None = None
) -> str:
    result = run_sdk_program(
        """
import sys
import time
from pathlib import Path

import meiva

harness, model, effort = sys.argv[1:]
message = meiva.self.restart(
    "Fixture letter for the next harness.",
    config_overlay={"harness": harness, "llm_model": model, "reasoning_effort": effort or None},
)
Path("restart-queued").write_text(message)
while not Path("release-restart").exists():
    time.sleep(0.05)
print(message)
""",
        harness,
        model,
        effort or "",
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    return result.stdout.strip()
