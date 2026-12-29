# meiva:note
# The onboarding collector, run on histories written here: every home is a `tmp_path`, never a real one.
# Tokens are assembled at run time so that no line of this file looks like a credential to a scanner.

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol, TextIO, cast

import pytest

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.packages.skills.indexing import builtin_skills, converge_skills
from meiva_builtins.skills.tests.skill_script import load_skill_script


class _Collector(Protocol):
    MAX_DOCUMENT_BYTES: int
    MAX_ALL_DOCUMENTS_BYTES: int
    MAX_SESSIONS: int
    MAX_SESSION_BYTES: int
    MAX_SKIPPED: int

    def main(self, argv: Sequence[str], home: Path, out: TextIO) -> int: ...


class _Screen(Protocol):
    WITHHELD: str

    def screen(self, text: str) -> str: ...


_SCRIPTS = ("platform", "meiva-guide", "onboarding", "migrate-from", "scripts")
collector = cast(_Collector, load_skill_script(*_SCRIPTS, "collect_agent_history.py"))
screening = cast(_Screen, load_skill_script(*_SCRIPTS, "credential_screen.py"))

_RANDOM = "aB3dE5gH7jK9" * 4
_PRIVATE_KEY = "\n".join(
    (
        "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
        "short/line",
        "-----END " + "OPENSSH PRIVATE KEY-----",
    )
)
_CREDENTIALS = {
    "anthropic": "sk-" + "ant-api03-" + _RANDOM,
    "openai": "sk-" + "proj-" + _RANDOM,
    "github": "gh" + "p_" + _RANDOM[:36],
    "github fine-grained": "github" + "_pat_" + _RANDOM,
    "aws id": "AK" + "IA" + "ABCDEFGH23456789",
    "aws secret": "aws_secret_access" + "_key = " + _RANDOM[:40],
    "google": "AI" + "za" + _RANDOM[:35],
    "slack": "xo" + "xb-" + "123456-abcdef",
    "jwt": "ey" + "JhbGciOiJub25lIn0." + "ey" + "JzdWIiOiJib2IifQ.",
    "bearer": "curl -H 'Authorization: Bearer" + " abc'",
    "cookie": "Cookie: session" + "=abc",
    "env": "export STRIPE" + "_KEY=abc",
    "json": '{"password"' + ': "abc"}',
    "url": "postgres://app" + ":abc@db.example.com/app",
    "flag": "deploy --api-key" + " abc",
    "curl user": "curl -u" + " bob:abc https://example.com",
    "prose": "my password is" + " swordfish",
    "prose without a verb": "password" + " hunter22",
    "chinese": "\u5bc6\u7801\u662f" + "swordfish",
    "unnamed random": "use " + _RANDOM,
    "unnamed hex": "0123456789abcdef" * 2,
    "split by an invisible character": "sk-" + "ant\u200b-api03-abcdefgh",
}


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(text, encoding="utf-8")
    return path


def _jsonl(rows: Sequence[Mapping[str, object]]) -> str:
    return "".join(json.dumps(row) + "\n" for row in rows)


def _claude_row(kind: str, number: int, content: object, **fields: object) -> dict[str, object]:
    message = {"role": kind, "id": f"m{number}", "content": content}
    return {
        "type": kind,
        "uuid": f"u{number}",
        "timestamp": "2026-05-01T10:00:00Z",
        "cwd": "/work/shop",
        "message": message,
        **fields,
    }


def _claude_said(*texts: str) -> list[dict[str, object]]:
    return [_claude_row("user", number, text) for number, text in enumerate(texts)]


def _claude_ran(*commands: str) -> list[dict[str, object]]:
    return [
        _claude_row(
            "assistant",
            number,
            [
                {
                    "type": "tool_use",
                    "id": f"c{number}",
                    "name": "Bash",
                    "input": {"command": command},
                }
            ],
        )
        for number, command in enumerate(commands)
    ]


def _codex_event(kind: str, **payload: object) -> dict[str, object]:
    return {
        "type": "event_msg",
        "timestamp": "2026-05-01T10:00:00Z",
        "payload": {"type": kind, "turn_id": "t1", **payload},
    }


def _codex_item(kind: str, identifier: str, **item: object) -> dict[str, object]:
    fields = {"type": kind, "id": identifier, **item}
    return _codex_event("item_completed", started_at_ms=1, completed_at_ms=2, item=fields)


def _codex_said(identifier: str, text: str) -> dict[str, object]:
    return _codex_item("UserMessage", identifier, content=[{"type": "text", "text": text}])


def _codex_ran(identifier: str, command: str) -> dict[str, object]:
    return _codex_item(
        "CommandExecution",
        identifier,
        command=["bash", "-lc", command],
        cwd="file:///work/api",
        status="completed",
        exit_code=0,
        duration={"secs": 1, "nanos": 0},
    )


def _claude_session(home: Path, rows: Sequence[Mapping[str, object]], name: str = "s1") -> Path:
    return _write(home / ".claude/projects/-work-shop" / f"{name}.jsonl", _jsonl(rows))


def _run(home: Path, *argv: str) -> str:
    out = io.StringIO()
    assert collector.main(argv, home, out) == 0
    return out.getvalue()


def _sources(home: Path, *argv: str) -> dict[str, dict[str, object]]:
    decoded = object_of(json.loads, _run(home, "--format", "json", *argv))
    assert is_object_list(decoded)
    sources: dict[str, dict[str, object]] = {}
    for source in decoded:
        assert is_object_dict(source)
        sources[str(source["tool"])] = source
    return sources


def _items(source: Mapping[str, object], name: str) -> list[dict[str, object]]:
    items = source[name]
    assert is_object_list(items)
    return [item for item in items if is_object_dict(item)]


def _skipped(source: Mapping[str, object]) -> dict[str, str]:
    return {Path(str(s["path"])).name: str(s["reason"]) for s in _items(source, "skipped")}


def test_a_claude_code_history_becomes_a_digest(tmp_path: Path) -> None:
    claude = tmp_path / ".claude"
    _ = _write(claude / "CLAUDE.md", "Use pnpm, never npm.\n")
    _ = _write(claude / "projects/-work-shop/memory/deploy.md", "Deploys go through staging.\n")
    _ = _write(claude / "skills/release/SKILL.md", "body of the skill")
    settings = {"model": "opus", "permissions": {"deny": ["Bash(git push:*)"]}, "verbose": True}
    _ = _write(claude / "settings.json", json.dumps(settings))
    session = _claude_session(
        tmp_path,
        [
            *_claude_said("Build the cart page", "[Request interrupted by user]", "Not that file"),
            *_claude_said("Always run the linter", "<command-name>/clear</command-name>", "Thanks"),
            _claude_row("user", 9, "From another agent", origin={"kind": "peer"}),
            *_claude_ran("pnpm test", "pnpm test", "pnpm test", "ls"),
        ],
    )

    source = _sources(tmp_path)["claude-code"]

    assert [d["text"] for d in _items(source, "documents")] == [
        "Use pnpm, never npm.",
        "Deploys go through staging.",
    ]
    assert source["skills"] == ["release"]
    assert is_object_dict(source["settings"])
    assert source["settings"]["lines"] == [
        "model: opus",
        "permissions.deny[]: Bash(git push:*)",
        "verbose: True",
    ]
    assert [(m["signal"], m["text"]) for m in _items(source, "messages")] == [
        ("after-interrupt", "Not that file"),
        ("preference-wording", "Always run the linter"),
        ("follow-up", "Thanks"),
    ]
    assert {m["path"] for m in _items(source, "messages")} == {str(session)}
    assert _items(source, "commands") == [
        {"project": "/work/shop", "command": "pnpm test", "uses": 3}
    ]
    assert [(p["path"], p["sessions"]) for p in _items(source, "projects")] == [("/work/shop", 1)]


def test_a_codex_history_becomes_a_digest(tmp_path: Path) -> None:
    codex = tmp_path / ".codex"
    _ = _write(codex / "AGENTS.md", "Prefer small pull requests.\n")
    _ = _write(codex / "config.toml", '[projects."/work/api"]\ntrust_level = "trusted"\n')
    rows = [
        {"type": "session_meta", "timestamp": "", "payload": {"id": "s", "cwd": "/work/api"}},
        _codex_said("i1", "Add the endpoint"),
        _codex_event("turn_aborted"),
        _codex_said("i2", "Use the existing router"),
        *(_codex_ran(f"c{n}", "cargo test --all") for n in range(3)),
    ]
    _ = _write(codex / "sessions/2026/05/01/rollout-2026-05-01T10-00-00-s.jsonl", _jsonl(rows))

    source = _sources(tmp_path)["codex"]

    assert [d["text"] for d in _items(source, "documents")] == ["Prefer small pull requests."]
    assert is_object_dict(source["settings"])
    assert source["settings"]["lines"] == ["projects./work/api.trust_level: trusted"]
    [message] = _items(source, "messages")
    assert (message["signal"], message["text"]) == ("after-interrupt", "Use the existing router")
    assert str(message["path"]).endswith("rollout-2026-05-01T10-00-00-s.jsonl")
    assert _items(source, "commands") == [
        {"project": "/work/api", "command": "cargo test --all", "uses": 3}
    ]
    assert source["unread_rows"] == 0


@pytest.mark.parametrize("name", _CREDENTIALS)
def test_a_line_with_a_credential_is_withheld_whole(name: str) -> None:
    text = f"before\nnote {_CREDENTIALS[name]} tail\nafter"

    assert screening.screen(text) == f"before\n{screening.WITHHELD}\nafter"


def test_a_private_key_is_withheld_to_its_end_or_to_the_end_of_the_text() -> None:
    whole = screening.screen(f"before\n{_PRIVATE_KEY}\nafter")
    unterminated = screening.screen("\n".join(_PRIVATE_KEY.splitlines()[:2]) + "\nafter")

    assert whole.splitlines() == ["before", *[screening.WITHHELD] * 3, "after"]
    assert unterminated.splitlines() == [screening.WITHHELD] * 3


@pytest.mark.parametrize(
    "line",
    [
        "Never commit secrets or tokens.",
        "Read the password from the keychain, not from a file.",
        "Run `uv run pytest tests/unit -q` before every push",
        "See /Users/alice/projects/shop2/src/components/CheckoutButton.tsx",
        "/h/.codex/sessions/2026/05/01/rollout-2026-05-01T10-00-00-"
        + "0196d3c2-1111-7222-8333-944445555666.jsonl",
    ],
)
def test_an_ordinary_line_passes_unchanged(line: str) -> None:
    assert screening.screen(line) == line


def test_no_credential_reaches_either_format_from_any_place_that_is_read(tmp_path: Path) -> None:
    everything = "\n".join([*_CREDENTIALS.values(), _PRIVATE_KEY])
    plain = "plainvalue"
    for name in ("CLAUDE.md", "projects/-work-shop/memory/note.md"):
        _ = _write(tmp_path / ".claude" / name, everything)
    _ = _write(tmp_path / ".codex/AGENTS.md", everything)
    settings = {
        "env": {"HARMLESS_NAME": plain},
        "apiKeyHelper": plain,
        "hooks": {"Stop": [{"command": plain}]},
        "permissions": {"allow": [f"Bash({value})" for value in _CREDENTIALS.values()]},
    }
    _ = _write(tmp_path / ".claude/settings.json", json.dumps(settings))
    config = (
        f'[mcp_servers.x]\nargs = ["{plain}"]\n[mcp_servers.x.env]\nHARMLESS_NAME = "{plain}"\n'
    )
    _ = _write(tmp_path / ".codex/config.toml", config)
    said = [f"Always use {value}" for value in _CREDENTIALS.values()]
    _ = _claude_session(
        tmp_path, [*_claude_said(*said, _PRIVATE_KEY), *_claude_ran(*said, *said, *said)]
    )
    # The CLIs' own credential files: never opened, so nothing in them has to be recognized.
    for name in (".claude/.credentials.json", ".codex/auth.json"):
        _ = _write(tmp_path / name, plain)

    for output in (_run(tmp_path), _run(tmp_path, "--format", "json")):
        assert screening.WITHHELD in output
        assert "HARMLESS_NAME (str, not shown)" in output
        for secret in (_RANDOM[:20], "swordfish", "hunter22", "abc", "short/line", plain):
            assert secret not in output


def test_links_below_the_directory_are_reported_and_not_followed(tmp_path: Path) -> None:
    home, outside = tmp_path / "home", tmp_path / "outside"
    _ = _write(outside / "private.md", "outside text")
    _ = _write(outside / "memory/linked.md", "outside text")
    _ = _write(outside / "session.jsonl", _jsonl(_claude_said("a", "outside text")))
    memory = home / ".claude/projects/-work-shop/memory"
    memory.mkdir(parents=True)
    (memory / "note.md").symlink_to(outside / "private.md")
    (home / ".claude/projects/other").symlink_to(outside)
    (memory.parent / "s.jsonl").symlink_to(outside / "session.jsonl")

    source = _sources(home)["claude-code"]

    assert "outside text" not in _run(home)
    assert set(_skipped(source)) == {"note.md", "linked.md", "s.jsonl", "session.jsonl"}
    assert all("symbolic link" in reason for reason in _skipped(source).values())


def test_a_directory_the_user_keeps_behind_a_link_is_read(tmp_path: Path) -> None:
    _ = _write(tmp_path / "dotfiles/claude/CLAUDE.md", "Use pnpm.")
    (tmp_path / ".claude").symlink_to(tmp_path / "dotfiles/claude")

    [document] = _items(_sources(tmp_path)["claude-code"], "documents")

    assert document["text"] == "Use pnpm."


def test_damaged_files_cost_only_themselves(tmp_path: Path) -> None:
    good = _jsonl(_claude_said("Start", "Keep this one"))
    damage = 'not json\n[1, 2]\n{"type": "user"}\n{"type": "user", "message": 3}\n' + "[" * 100_000
    path = _claude_session(tmp_path, [])
    _ = path.write_bytes(damage.encode() + b"\n\xff\xfe\n" + good.encode() + b'{"type": "us')
    _ = _write(tmp_path / ".claude/settings.json", "{broken")
    _ = _write(tmp_path / ".codex/config.toml", "= broken")
    _ = _write(tmp_path / ".codex/sessions/2026/05/01/r.jsonl", '{"type": "event_msg"}\n{}\n')

    sources = _sources(tmp_path)

    claude, codex = sources["claude-code"], sources["codex"]
    assert [m["text"] for m in _items(claude, "messages")] == ["Keep this one"]
    assert claude["unread_rows"] == 6
    assert codex["unread_rows"] == 2
    assert "could not be parsed" in _skipped(claude)["settings.json"]
    assert "could not be parsed" in _skipped(codex)["config.toml"]


def test_an_absent_history_is_said_to_be_absent(tmp_path: Path) -> None:
    (tmp_path / ".codex").mkdir()

    sources = _sources(tmp_path)

    assert (sources["claude-code"]["found"], sources["codex"]["found"]) == (False, True)
    assert "Not found on this machine." in _run(tmp_path)


def test_a_long_document_is_cut_at_a_line_and_marked(tmp_path: Path) -> None:
    line = "x" * 99 + "\n"
    count = collector.MAX_DOCUMENT_BYTES // 100 + 5
    _ = _write(tmp_path / ".claude/CLAUDE.md", line * count)

    [document] = _items(_sources(tmp_path)["claude-code"], "documents")

    assert document["truncated"] is True
    assert set(str(document["text"]).splitlines()) == {line.strip()}
    assert len(str(document["text"])) <= collector.MAX_DOCUMENT_BYTES
    assert "CLAUDE.md (beginning only)" in _run(tmp_path)


def test_documents_past_the_budget_are_named_and_not_read(tmp_path: Path) -> None:
    fit = collector.MAX_ALL_DOCUMENTS_BYTES // collector.MAX_DOCUMENT_BYTES
    for number in range(fit + 2):
        note = tmp_path / f".claude/projects/p/memory/{number}.md"
        _ = _write(note, "x\n" * collector.MAX_DOCUMENT_BYTES)

    source = _sources(tmp_path)["claude-code"]

    assert len(_items(source, "documents")) == fit
    assert len(_skipped(source)) == 2
    assert all("budget" in reason for reason in _skipped(source).values())


def test_only_the_start_of_a_huge_session_is_read(tmp_path: Path) -> None:
    padding = _claude_row("user", 5, "y" * collector.MAX_SESSION_BYTES)
    _ = _claude_session(
        tmp_path, [*_claude_said("Start", "Early"), padding, *_claude_said("Start", "Late")]
    )

    source = _sources(tmp_path)["claude-code"]

    assert [m["text"] for m in _items(source, "messages")] == ["Early"]


def test_the_newest_sessions_are_the_ones_read(tmp_path: Path) -> None:
    for number in range(collector.MAX_SESSIONS + 1):
        path = _claude_session(tmp_path, _claude_said("Start", f"Note {number}"), f"s{number}")
        os.utime(path, (1_700_000_000 + number, 1_700_000_000 + number))

    source = _sources(tmp_path)["claude-code"]

    assert (source["sessions_found"], source["sessions_read"]) == (
        collector.MAX_SESSIONS + 1,
        collector.MAX_SESSIONS,
    )
    texts = [m["text"] for m in _items(source, "messages")]
    assert texts[0] == f"Note {collector.MAX_SESSIONS}"
    assert "Note 0" not in texts


def test_a_shortened_list_of_skipped_files_says_so(tmp_path: Path) -> None:
    memory = tmp_path / ".claude/projects/p/memory"
    memory.mkdir(parents=True)
    for number in range(collector.MAX_SKIPPED + 1):
        (memory / f"{number}.md").symlink_to(tmp_path / "nowhere")

    title = f"Skipped (first {collector.MAX_SKIPPED} of {collector.MAX_SKIPPED + 1})"

    assert title in _run(tmp_path)
    assert title in _run(tmp_path, "--dry-run")


def test_a_dry_run_lists_the_files_and_opens_none(tmp_path: Path) -> None:
    files = [
        _write(tmp_path / ".claude/CLAUDE.md", "Use pnpm."),
        _write(tmp_path / ".claude/settings.json", "{}"),
        _claude_session(tmp_path, _claude_said("Start", "Keep")),
    ]
    # A file nobody may open: a run that tried would report it as unreadable.
    for path in files:
        path.chmod(0)

    plan = _sources(tmp_path, "--dry-run")["claude-code"]

    assert [f["path"] for f in _items(plan, "files")] == [str(path) for path in files]
    assert plan["skipped"] == []
    assert "CLAUDE.md (9 bytes)" in _run(tmp_path, "--dry-run")


def test_the_directories_can_be_named(tmp_path: Path) -> None:
    _ = _write(tmp_path / "elsewhere/CLAUDE.md", "Use pnpm.")

    source = _sources(tmp_path, "--claude-dir", str(tmp_path / "elsewhere"))["claude-code"]

    assert [d["text"] for d in _items(source, "documents")] == ["Use pnpm."]


def test_a_quoted_file_cannot_close_its_fence(tmp_path: Path) -> None:
    _ = _write(tmp_path / ".claude/CLAUDE.md", "````\n# Not a heading of the report\n````")

    assert "`````\n````\n# Not a heading of the report\n````\n`````" in _run(tmp_path)


def test_the_first_command_of_the_guide_runs_from_the_installed_skills(tmp_path: Path) -> None:
    guide_skill = builtin_skills(Path(__file__).resolve().parents[2])["meiva-guide"]
    _ = converge_skills(tmp_path / ".meiva/skills", {guide_skill.name: guide_skill})
    _ = _write(tmp_path / ".claude/CLAUDE.md", "Use tabs.\n")
    guide = (
        Path(__file__).resolve().parents[1]
        / "skills/platform/meiva-guide/onboarding/migrate-from/import-history.md"
    )
    assert guide.is_relative_to(guide_skill.source)
    command = re.search(r"```bash\n(.*?)```", guide.read_text(encoding="utf-8"), re.DOTALL)
    assert command is not None

    done = subprocess.run(  # noqa: S603 - the guide's own command, on a home written here
        ["bash", "-c", command[1]],
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "MEIVA_PYTHON": sys.executable},
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    assert "CLAUDE.md" in done.stdout
