import json
import re
from pathlib import Path

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

_ADDED_CONTEXT_NOTES = (
    "Context from MMH",
    "Timezone from MMH",
    "Agent id from MMH",
    "Memory from MMH",
    "Agent memory from MMH",
    "Inherited memory from MMH",
    "Notice from MMH (context window ",
    "Preloaded skills from MMH",
    "Project skills from MMH",
    "Skill recall from MMH",
    "Harness handoff from MMH",
    "Predecessor letter delivered by MMH",
    "Harness switch from MMH",
)


def fixture_inbox(sent: str, record: Path | None = None) -> tuple[str, bool]:
    lead = "<system_note>\n"
    tail = "\n</system_note>\n\n"
    guidance = "Notice from MMH (turn guidance)"
    ruled = (
        record is not None and record.is_file() and guidance in record.read_text(encoding="utf-8")
    )
    while sent.startswith(lead):
        heading = sent[len(lead) :].partition("\n")[0]
        if not heading.startswith((*_ADDED_CONTEXT_NOTES, guidance)) or tail not in sent:
            break
        ruled |= heading.startswith(guidance)
        sent = sent.partition(tail)[2]
    if sent.startswith(lead + "Notice from MMH (reply visibility)"):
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
