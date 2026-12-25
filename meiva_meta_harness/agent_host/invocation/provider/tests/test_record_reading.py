"""A record read on from where the last read ended gives what one read of the whole record gives."""

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from base.host.boundary.untyped import object_of
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurnStatus,
    RecordScan,
)
from meiva_meta_harness.agent_host.invocation.provider.records.claude_record import (
    ClaudeReading,
    follow_claude_record,
    read_claude_turn_reply_with_work,
    scan_claude_context,
)
from meiva_meta_harness.agent_host.invocation.provider.records.codex_record import (
    CodexReading,
    follow_codex_record,
    read_codex_turn_reply_with_work,
    scan_codex_context,
)
from meiva_meta_harness.agent_host.invocation.provider.records.recorded_calls import (
    CallReader,
    RecordedCall,
    RecordHome,
)

_SESSION = str(UUID(int=1))
_NOW = datetime(2026, 12, 24, tzinfo=UTC)
_KEYS = tuple(f"input-{n}" for n in range(1, 9))

type _Row = dict[str, object]
type _Turn = tuple[str, object]
type _Facts = tuple[RecordScan, tuple[_Turn, ...]]


def _claude(kind: str, identifier: str, **fields: object) -> _Row:
    return {
        "type": kind,
        "uuid": identifier,
        "sessionId": _SESSION,
        "isSidechain": False,
        "timestamp": "2026-12-24T00:00:00Z",
        **fields,
    }


def _said(identifier: str, message: str, *blocks: _Row, stop: str | None, tokens: int = 1) -> _Row:
    return _claude(
        "assistant",
        identifier,
        message={
            "id": message,
            "role": "assistant",
            "model": "model",
            "content": list(blocks),
            "stop_reason": stop,
            "usage": {"input_tokens": 3, "output_tokens": tokens},
        },
    )


def _asked(key: str, text: str = "question") -> _Row:
    return _claude("user", key_uuid(key), message={"role": "user", "content": text})


def _text(text: str) -> _Row:
    return {"type": "text", "text": text}


def _call(identifier: str) -> _Row:
    return {"type": "tool_use", "id": identifier, "name": "Bash", "input": {"command": "true"}}


def _output(row: str, call: str) -> _Row:
    block = {"type": "tool_result", "tool_use_id": call, "content": "done"}
    return _claude("user", row, message={"role": "user", "content": [block]})


def _claude_rows() -> list[_Row]:
    first, second, third, fourth, fifth, sixth, seventh, _ = _KEYS
    return [
        {"type": "mode", "sessionId": _SESSION},
        _asked(first),
        _said("a1", "m1", _call("c1"), stop="tool_use"),
        _output("r1", "c1"),
        {**_said("s1", "side", _text("aside"), stop="end_turn"), "isSidechain": True}
        | {"agentId": "helper"},
        _said("a2", "m2", _text("part one"), stop="end_turn", tokens=1),
        _said("a3", "m2", _text("part two"), stop="end_turn", tokens=5),
        # An input that joins the running turn.
        _asked(second),
        _said("a4", "m4", _call("c4"), stop="tool_use"),
        _claude(
            "attachment",
            "q3",
            attachment={
                "type": "queued_command",
                "prompt": "also",
                "source_uuid": key_uuid(third),
            },
        ),
        _output("r4", "c4"),
        _said("a5", "m5", _text("both"), stop="end_turn"),
        # The CLI was killed in this turn, and the next one began after it was resumed.
        _asked(fourth),
        _said("a6", "m6", _call("c6"), stop="tool_use"),
        _asked(fifth),
        _output("lost", "call-of-no-row"),
        _said("a7", "m7", _text("resumed"), stop="end_turn"),
        _claude("system", "compact", subtype="compact_boundary"),
        _claude(
            "user",
            "summary",
            isCompactSummary=True,
            message={"role": "user", "content": "what was said"},
        ),
        _asked(sixth),
        _claude(
            "user",
            "stopped",
            message={"role": "user", "content": [_text("[Request interrupted by user]")]},
        ),
        # Typed into the CLI by a person, so no input of ours.
        _claude("user", "typed", message={"role": "user", "content": "by hand"}),
        _said("a8", "m8", _text("to the person"), stop="end_turn"),
        _asked(seventh),
        _claude(
            "assistant",
            "failed",
            isApiErrorMessage=True,
            message={"id": "m9", "model": "<synthetic>", "content": [_text("overloaded")]},
        ),
        _asked(_KEYS[7]),
        _said("a10", "m10", _text("last"), stop="end_turn"),
    ]


def _event(kind: str, turn: str, **payload: object) -> _Row:
    return {
        "type": "event_msg",
        "timestamp": "2026-12-24T00:00:00Z",
        "payload": {"type": kind, "turn_id": turn, "root_turn_id": turn, **payload},
    }


def _started(turn: str) -> _Row:
    source = {"turn_id": turn, "root_turn_id": turn, "parent_turn_id": None, "turn_trigger": None}
    return _event("task_started", turn, turn_attribution=source)


def _item(turn: str, kind: str, identifier: str, **item: object) -> _Row:
    return _event(
        "item_completed",
        turn,
        thread_id=_SESSION,
        started_at_ms=1797033600000,
        completed_at_ms=1797033600001,
        item={"type": kind, "id": identifier, **item},
    )


def _codex_input(turn: str, key: str) -> _Row:
    return _item(turn, "UserMessage", f"in-{key}", client_id=key, content=[_text("question")])


def _codex_answer(turn: str, text: str) -> list[_Row]:
    usage = {"input_tokens": 3, "output_tokens": 1}
    said = _item(
        turn,
        "AgentMessage",
        f"out-{turn}",
        phase="final_answer",
        content=[{"type": "Text", "text": text}],
    )
    return [
        said,
        {
            "type": "token_usage_record",
            "timestamp": "2026-12-24T00:00:00Z",
            "payload": {"response_id": f"response-{turn}", "model": "model", "usage": usage},
        },
        _event("task_complete", turn, last_agent_message=text),
    ]


def _codex_rows() -> list[_Row]:
    turns = tuple(f"turn-{n}" for n in range(1, 8))
    return [
        {
            "type": "session_meta",
            "timestamp": "2026-12-24T00:00:00Z",
            "payload": {"id": _SESSION},
        },
        _started(turns[0]),
        _codex_input(turns[0], _KEYS[0]),
        *_codex_answer(turns[0], "one"),
        _started(turns[1]),
        _codex_input(turns[1], _KEYS[1]),
        _codex_input(turns[1], _KEYS[2]),
        *_codex_answer(turns[1], "both"),
        # Codex was killed in this turn, and the next one began after it was resumed.
        _started(turns[2]),
        _codex_input(turns[2], _KEYS[3]),
        _started(turns[3]),
        _codex_input(turns[3], _KEYS[4]),
        *_codex_answer(turns[3], "resumed"),
        _started(turns[4]),
        _codex_input(turns[4], _KEYS[5]),
        _event("turn_aborted", turns[4]),
        # A turn Codex began by itself.
        _started(turns[5]),
        *_codex_answer(turns[5], "on its own"),
        _started(turns[6]),
        _codex_input(turns[6], _KEYS[6]),
        _codex_input(turns[6], _KEYS[7]),
        *_codex_answer(turns[6], "last"),
    ]


@dataclass
class _ClaudeCli:
    root: Path
    rows: list[_Row] = field(default_factory=_claude_rows)
    held: ClaudeReading | None = None

    @property
    def path(self) -> Path:
        return project_record_path(self.home.provider_home, self.root, _SESSION)

    @property
    def home(self) -> RecordHome:
        return RecordHome("claude_code", self.root / "home")

    def look(self, keys: tuple[str, ...], *, alive: bool) -> _Facts | None:
        read = follow_claude_record(self.home.provider_home, self.root, _SESSION, keys, self.held)
        assert read is not None
        context, self.held = read
        scan = scan_claude_context(context, now=_NOW, writer_alive=alive)
        return scan, _replies(
            scan,
            lambda turn, key: read_claude_turn_reply_with_work(
                context, turn, key, project_reply="\n".join
            ),
        )


@dataclass
class _CodexCli:
    root: Path
    rows: list[_Row] = field(default_factory=_codex_rows)
    held: CodexReading | None = None

    @property
    def path(self) -> Path:
        folder = self.home.provider_home / "sessions" / "2026" / "12" / "24"
        return folder / f"rollout-local-{_SESSION}.jsonl"

    @property
    def home(self) -> RecordHome:
        return RecordHome("codex", self.root / "home")

    def look(self, keys: tuple[str, ...], *, alive: bool) -> _Facts | None:
        read = follow_codex_record(self.home.provider_home, _SESSION, keys, self.held)
        assert read is not None
        analysis, self.held = read
        scan = scan_codex_context(analysis, now=_NOW, writer_alive=alive)
        return scan, _replies(
            scan,
            lambda turn, key: read_codex_turn_reply_with_work(
                analysis, turn, key, public_text=lambda text: text
            ),
        )


def _replies(scan: RecordScan, read: Callable[[str, str | None], object]) -> tuple[_Turn, ...]:
    return tuple(
        (turn.turn_key, read(turn.result.provider_turn_id, next(iter(turn.input_keys), None)))
        for turn in scan.turns
        if turn.status is ProjectedTurnStatus.COMPLETED
    )


_Cli = _ClaudeCli | _CodexCli


_CLIS: dict[str, type[_Cli]] = {"claude": _ClaudeCli, "codex": _CodexCli}


@pytest.fixture(params=list(_CLIS))
def cli(request: pytest.FixtureRequest, tmp_path: Path) -> _Cli:
    made = _CLIS[str(object_of(getattr, request, "param"))](tmp_path.resolve())
    made.path.parent.mkdir(parents=True)
    return made


def _lines(rows: list[_Row]) -> list[bytes]:
    return [json.dumps(row).encode() + b"\n" for row in rows]


def _whole(cli: _Cli, keys: tuple[str, ...], *, alive: bool) -> _Facts | None:
    return type(cli)(cli.root).look(keys, alive=alive)


def _book(reader: CallReader, cli: _Cli, booked: dict[str, RecordedCall]) -> None:
    unread = reader.unread(cli.home, _SESSION)
    booked.update({call.call_id: call for call in unread.calls})
    reader.confirm(unread)


def test_rows_read_as_they_are_added_give_what_the_whole_record_gives(cli: _Cli) -> None:
    lines = _lines(cli.rows)
    reader, booked = CallReader(), dict[str, RecordedCall]()
    _ = cli.path.write_bytes(lines[0])
    _ = cli.look((), alive=True)
    first = cli.held
    for at, line in enumerate(lines[1:], 1):
        text = b"".join(lines[: at + 1])
        keys = tuple(key for key in _KEYS if key.encode() in text or key_uuid(key).encode() in text)
        # The CLI is seen while it writes the row, and once more when the row is complete.
        for part in (line[: len(line) // 2], line[len(line) // 2 :]):
            with cli.path.open("ab") as record:
                _ = record.write(part)
            for alive in (True, False):
                assert cli.look(keys, alive=alive) == _whole(cli, keys, alive=alive)
            _book(reader, cli, booked)
    assert cli.held is first
    whole = CallReader().unread(cli.home, _SESSION)
    assert booked == {call.call_id: call for call in whole.calls}
    facts = cli.look(_KEYS, alive=True)
    assert facts is not None and not facts[0].gaps
    taken = [key for turn in facts[0].turns for key in turn.input_keys]
    assert sorted(taken) == sorted(_KEYS)


def _cut_and_go_on(path: Path, lines: list[bytes]) -> None:
    with path.open("r+b") as record:
        _ = record.truncate(sum(map(len, lines[:-9])))
        _ = record.seek(0, os.SEEK_END)
        _ = record.write(b"".join(lines[-3:]) * 40)


def _drop_a_row(path: Path, lines: list[bytes]) -> None:
    _ = path.write_bytes(b"".join([*lines[:3], *lines[4:], *lines[-1:] * 9]))


def _replace(path: Path, lines: list[bytes]) -> None:
    other = path.with_name("other")
    _ = other.write_bytes(b"".join(lines[:-6]))
    _ = other.replace(path)


def _reopen_the_turns(path: Path, lines: list[bytes]) -> None:
    before = path.stat()
    text = b"".join(lines).replace(b'"end_turn"', b'"tool_use"')
    _ = path.write_bytes(text.replace(b'"task_complete"', b'"task_finished"'))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1))
    assert path.stat().st_size == before.st_size


@pytest.mark.parametrize("change", [_cut_and_go_on, _drop_a_row, _replace, _reopen_the_turns])
def test_a_record_that_was_changed_is_read_from_its_start(
    cli: _Cli, change: Callable[[Path, list[bytes]], None]
) -> None:
    # The last row is long, so that a change can be far from the end of what was read.
    lines = _lines([*cli.rows, {"type": "mode", "sessionId": _SESSION, "pad": "x" * 100_000}])
    reader, booked = CallReader(), dict[str, RecordedCall]()
    _ = cli.path.write_bytes(b"".join(lines))
    before = cli.look(_KEYS, alive=True)
    _book(reader, cli, booked)
    change(cli.path, lines)
    after = cli.look(_KEYS, alive=True)
    _book(reader, cli, booked)
    assert after == _whole(cli, _KEYS, alive=True) != before
    for call in CallReader().unread(cli.home, _SESSION).calls:
        assert booked[call.call_id] == call


def test_an_input_that_becomes_known_after_its_row_was_read_is_found(cli: _Cli) -> None:
    _ = cli.path.write_bytes(b"".join(_lines(cli.rows)))
    _ = cli.look(_KEYS[1:], alive=True)
    assert cli.look(_KEYS, alive=True) == _whole(cli, _KEYS, alive=True)
