from __future__ import annotations

import json
import stat
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from meiva_builtins.skills.tests.skill_script import load_skill_script

collect = cast(Any, load_skill_script("platform", "meiva-self-evolution", "scripts", "collect.py"))
mine = cast(Any, load_skill_script("platform", "meiva-self-evolution", "scripts", "mine.py"))

_NOW = datetime(2026, 1, 15, tzinfo=UTC)
_A, _B, _OLD, _TEST = (f"0190a000-0000-7000-8000-00000000000{n}" for n in range(1, 5))
_HEADER = "alias\tuuid\tnode\tharness\tvisible\tlabel\tlast_active_at"


def _row(alias: str, uuid: str, label: str = "-", active: str = "2026-01-10T00:00:00+00:00") -> str:
    return f"{alias}\t{uuid}\tfirst\tmeiva\tyes\t{label}\t{active}"


def _page(*texts: tuple[str, str], after: str | None = None) -> str:
    return json.dumps(
        {
            "head_seq": "9",
            "head_rev": "9",
            "items": [
                {
                    "seq": seq,
                    "rev": seq,
                    "item_id": f"i{seq}",
                    "kind": kind,
                    "status": "completed",
                    "source": "user" if kind == "user_message" else None,
                    "payload": "sample",
                    "created_at": "2026-01-10T00:00:00Z",
                }
                for seq, kind in texts
            ],
            "next_after_seq": after,
            "run_status": "idle",
            "server_now": "2026-01-15T00:00:00Z",
        }
    )


class _Meiva:
    """A made-up cluster: one Agent whose timeline cannot be read, one host that is silent."""

    def __init__(self, *, silent: str = "", broken: str = "") -> None:
        self.silent, self.broken = silent, broken
        self.calls: list[list[str]] = []

    def __call__(self, arguments: Sequence[str]) -> Any:
        self.calls.append(list(arguments))
        if arguments[1] == "ls":
            rows = [
                _row("1", _A),
                _row("-", _B),
                _row("3", _OLD, active="2025-12-01T00:00:00+00:00"),
                _row("4", _TEST, label="TEST-probe"),
            ]
            err = f"incomplete: {self.silent}\n" if self.silent else ""
            return collect.Reply(0, "\n".join([_HEADER, *rows]) + "\n", err)
        agent, after = arguments[2], arguments[4]
        if agent == self.broken:
            return collect.Reply(1, "", "meiva agents: host is unreachable\n")
        if after == "0":
            return collect.Reply(0, _page(("1", "user_message"), after="1"), "")
        return collect.Reply(0, _page(("2", "assistant_message")), "")


def _run(meiva: _Meiva, home: Path, *argv: str) -> tuple[int, list[dict[str, Any]], Any]:
    code = collect.main(argv, home=home, now=_NOW, meiva=meiva)
    dataset, coverage = sorted(
        (home / "self_evolution" / "dataset").iterdir(), key=lambda p: p.suffix != ".jsonl"
    )
    records = [json.loads(line) for line in dataset.read_text().splitlines()]
    return code, records, json.loads(coverage.read_text())


def test_reads_every_active_agents_whole_timeline(tmp_path: Path) -> None:
    meiva = _Meiva()

    code, records, coverage = _run(meiva, tmp_path)

    assert code == 0
    assert [r["agent"] for r in records] == [_A, _B]
    assert [line["kind"] for line in records[0]["transcript"]] == [
        "user_message",
        "assistant_message",
    ]
    assert [c[4] for c in meiva.calls[1:]] == ["0", "1", "0", "1"]
    assert (coverage["agents_read"], coverage["test_agents_excluded"]) == (2, 1)
    for path in (tmp_path / "self_evolution" / "dataset").iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_silent_host_and_an_unreadable_agent_are_reported_as_gaps(
    tmp_path: Path, capsys: Any
) -> None:
    code, records, coverage = _run(_Meiva(silent="second", broken=_B), tmp_path)

    assert code == 1
    assert [r["agent"] for r in records] == [_A]
    assert coverage["unavailable_hosts"] == ["second"]
    assert [f["agent"] for f in coverage["failed_agents"]] == [_B]
    err = capsys.readouterr().err
    assert "host did not answer: second" in err and _B in err


def test_agent_and_skill_narrow_the_dataset(tmp_path: Path) -> None:
    code, records, coverage = _run(_Meiva(), tmp_path, "--agent", "1", "--agent", "99")

    assert code == 1
    assert [r["alias"] for r in records] == [1]
    assert coverage["unknown_agents"] == ["99"]
    assert _run(_Meiva(), tmp_path / "other", "--skill", "gmail")[1] == []


def test_mine_reads_what_collect_wrote(tmp_path: Path, capsys: Any) -> None:
    _ = _run(_Meiva(), tmp_path)
    (tmp_path / "self_evolution" / "dataset" / "2026-01-15T000000000000Z.coverage.json").unlink()
    _ = capsys.readouterr()

    mine.main([], home=tmp_path)

    assert "(2 runs total)" in capsys.readouterr().out
