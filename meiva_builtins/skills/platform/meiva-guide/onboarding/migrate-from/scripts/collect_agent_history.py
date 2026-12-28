#!/usr/bin/env python3
"""Digest the Claude Code and Codex history on this machine for an onboarding agent.

Reads a bounded part of `~/.claude` and `~/.codex` and prints a report; writes nothing.

    "$MEIVA_PYTHON" collect_agent_history.py --dry-run        # list the files, open none
    "$MEIVA_PYTHON" collect_agent_history.py                  # Markdown
    "$MEIVA_PYTHON" collect_agent_history.py --format json

It opens only the files `_LAYOUTS` names, so the CLIs' credential files are never read, and it follows
no symbolic link below either directory. What to do with the report: `../import-history.md`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tomllib
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

sys.path.insert(0, str(Path(__file__).resolve().parent))

from credential_screen import screen
from history_digest import (
    Row,
    SessionFacts,
    Signal,
    claude_session,
    codex_session,
    setting_lines,
)
from history_report import (
    Command,
    Document,
    Message,
    PlannedFile,
    Project,
    Settings,
    Skipped,
    SkipReason,
    SourcePlan,
    SourceReport,
    plan_markdown,
    report_markdown,
)

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.session.transcript.record_file import Position, rows_after

# The limits keep the whole report small enough for one agent to read in one sitting, and a run short
# on a history of any size.
#
# Instruction and memory files are written to be loaded into a prompt, so real ones are a few KiB; a
# longer one is a log, and its beginning says what it is.
MAX_DOCUMENT_BYTES = 16 * 1024
# Roughly 25,000 tokens of documents per tool.
MAX_ALL_DOCUMENTS_BYTES = 96 * 1024
# Settings are a page of values, except for permission lists, which grow without end.
MAX_SETTINGS_BYTES = 256 * 1024
MAX_SETTING_LINES = 150
# Recent habits are the ones that still hold, and 40 sessions are weeks of daily use.
MAX_SESSIONS = 40
# The start of a session: most sessions fit whole, and one with pasted images can reach hundreds of MiB.
MAX_SESSION_BYTES = 2 * 1024 * 1024
# Twice is a retry; three times is a habit.
MIN_COMMAND_USES = 3
MAX_COMMANDS = 30
MAX_PROJECTS = 30
MAX_MESSAGES = 60
MAX_SKILLS = 100
MAX_SKIPPED = 50


@dataclass(frozen=True, slots=True)
class Layout:
    """Where one CLI keeps what is worth reading, as globs below its directory."""

    tool: str
    directory: str
    # In order of worth: the document budget is spent from the left.
    documents: tuple[str, ...]
    settings: str
    parse_settings: Callable[[str], object]
    sessions: str
    read_session: Callable[[Sequence[Row]], SessionFacts]


_LAYOUTS = (
    Layout(
        tool="claude-code",
        directory=".claude",
        documents=("CLAUDE.md", "rules/*.md", "projects/*/memory/*.md"),
        settings="settings.json",
        parse_settings=json.loads,
        sessions="projects/*/*.jsonl",
        read_session=claude_session,
    ),
    Layout(
        tool="codex",
        directory=".codex",
        documents=("AGENTS.md",),
        settings="config.toml",
        parse_settings=tomllib.loads,
        sessions="sessions/*/*/*/*.jsonl",
        read_session=codex_session,
    ),
)


@dataclass(frozen=True, slots=True)
class Found:
    """The files of one CLI a run opens, chosen without opening any."""

    layout: Layout
    root: Path
    documents: tuple[Path, ...]
    settings: tuple[Path, ...]
    sessions: tuple[Path, ...]
    sessions_found: int
    skipped: tuple[Skipped, ...]

    def plan(self) -> SourcePlan:
        files = (*self.documents, *self.settings, *self.sessions)
        return SourcePlan(
            tool=self.layout.tool,
            root=screen(str(self.root)),
            found=self.root.is_dir(),
            files=tuple(PlannedFile(screen(str(path)), path.stat().st_size) for path in files),
            skipped_found=len(self.skipped),
            skipped=self.skipped[:MAX_SKIPPED],
        )


def find(layout: Layout, root: Path) -> Found:
    skipped: list[Skipped] = []

    def matching(pattern: str) -> list[Path]:
        files: list[Path] = []
        for path in root.glob(pattern):
            if _behind_link(root, path):
                skipped.append(Skipped(screen(str(path)), SkipReason.SYMLINK))
            elif path.is_file():
                files.append(path)
        return sorted(files, key=lambda path: (-path.stat().st_mtime, path))

    documents: list[Path] = []
    budget = MAX_ALL_DOCUMENTS_BYTES
    for path in (path for pattern in layout.documents for path in matching(pattern)):
        budget -= min(path.stat().st_size, MAX_DOCUMENT_BYTES)
        if budget >= 0:
            documents.append(path)
        else:
            skipped.append(Skipped(screen(str(path)), SkipReason.OVER_BUDGET))
    settings = matching(layout.settings)
    sessions = matching(layout.sessions)
    return Found(
        layout=layout,
        root=root,
        documents=tuple(documents),
        settings=tuple(settings),
        sessions=tuple(sessions[:MAX_SESSIONS]),
        sessions_found=len(sessions),
        skipped=tuple(skipped),
    )


# The user names `root` and may keep it behind a link. Below it a link can lead anywhere, such as from
# a memory folder to a private key, so none is followed, wherever it points.
def _behind_link(root: Path, path: Path) -> bool:
    return os.path.realpath(path) != os.path.join(os.path.realpath(root), path.relative_to(root))


# The first `limit` bytes, cut back to a whole line: half a line could hold half a credential, which
# the screen would not know.
def _read_start(path: Path, limit: int) -> tuple[bytes, bool]:
    with path.open("rb") as file:
        data = file.read(limit + 1)
    if len(data) <= limit:
        return data, False
    return data[: data.rfind(b"\n", 0, limit) + 1], True


def collect(found: Found) -> SourceReport:
    skipped: list[Skipped] = []

    def start_of(path: Path, limit: int) -> tuple[bytes, bool] | None:
        try:
            return _read_start(path, limit)
        except OSError:
            skipped.append(Skipped(screen(str(path)), SkipReason.UNREADABLE))
            return None

    documents: list[Document] = []
    for path in found.documents:
        if (start := start_of(path, MAX_DOCUMENT_BYTES)) is not None:
            text = start[0].decode("utf-8", "replace")
            documents.append(Document(screen(str(path)), screen(text), start[1]))

    settings: Settings | None = None
    for path in found.settings:
        if (start := start_of(path, MAX_SETTINGS_BYTES)) is not None:
            settings = _settings(found.layout, path, start[0])
            if settings is None:
                skipped.append(Skipped(screen(str(path)), SkipReason.MALFORMED))

    sessions: list[tuple[Path, SessionFacts]] = []
    for path in found.sessions:
        if (start := start_of(path, MAX_SESSION_BYTES)) is not None:
            rows = [raw.row for raw in rows_after(Position(0, 0, 0, ""), start[0])]
            sessions.append((path, found.layout.read_session(rows)))

    return SourceReport(
        tool=found.layout.tool,
        root=screen(str(found.root)),
        found=found.root.is_dir(),
        documents=tuple(documents),
        settings=settings,
        # Names only, so a skill that is a link needs no following.
        skills=tuple(
            screen(path.name)
            for path in sorted(found.root.glob("skills/*"))
            if not path.name.startswith(".")
        )[:MAX_SKILLS],
        sessions_found=found.sessions_found,
        sessions_read=len(sessions),
        unread_rows=sum(facts.unread_rows for _, facts in sessions),
        projects=_projects(sessions),
        commands=_commands(facts for _, facts in sessions),
        messages=_messages(sessions),
        skipped_found=len(found.skipped) + len(skipped),
        skipped=(*found.skipped, *skipped)[:MAX_SKIPPED],
    )


def _settings(layout: Layout, path: Path, data: bytes) -> Settings | None:
    try:
        parsed = object_of(layout.parse_settings, data.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if not is_object_dict(parsed):
        return None
    lines = setting_lines(parsed)
    return Settings(
        path=screen(str(path)),
        lines=tuple(screen(line) for line in lines[:MAX_SETTING_LINES]),
        lines_left_out=max(0, len(lines) - MAX_SETTING_LINES),
    )


# `sessions` is newest first, so the first file of a project is its latest.
def _projects(sessions: Sequence[tuple[Path, SessionFacts]]) -> tuple[Project, ...]:
    counts = Counter(facts.project for _, facts in sessions if facts.project)
    latest: dict[str, str] = {}
    for path, facts in sessions:
        if facts.project and facts.project not in latest:
            modified = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            latest[facts.project] = modified.date().isoformat()
    return tuple(
        Project(screen(project), count, latest[project])
        for project, count in counts.most_common(MAX_PROJECTS)
    )


def _commands(sessions: Iterable[SessionFacts]) -> tuple[Command, ...]:
    counts = Counter(
        (facts.project or "", command) for facts in sessions for command in facts.commands
    )
    return tuple(
        Command(screen(project), screen(command), uses)
        for (project, command), uses in counts.most_common(MAX_COMMANDS)
        if uses >= MIN_COMMAND_USES
    )


def _messages(sessions: Iterable[tuple[Path, SessionFacts]]) -> tuple[Message, ...]:
    first: dict[str, Message] = {}
    for path, facts in sessions:
        for message in facts.messages:
            if message.text not in first:
                first[message.text] = Message(
                    signal=message.signal,
                    text=screen(message.text),
                    project=screen(facts.project or ""),
                    path=screen(str(path)),
                )
    strongest = list(Signal)
    return tuple(sorted(first.values(), key=lambda m: strongest.index(m.signal))[:MAX_MESSAGES])


class Args(argparse.Namespace):
    claude_dir: Path
    codex_dir: Path
    format: str
    dry_run: bool


def main(argv: Sequence[str], home: Path, out: TextIO) -> int:
    parser = argparse.ArgumentParser(
        description="Digest this machine's Claude Code and Codex history for onboarding. Writes nothing."
    )
    for layout in _LAYOUTS:
        _ = parser.add_argument(
            f"--{layout.directory.removeprefix('.')}-dir",
            type=Path,
            default=home / layout.directory,
            help=f"the {layout.tool} directory (default: ~/{layout.directory})",
        )
    _ = parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    _ = parser.add_argument(
        "--dry-run", action="store_true", help="list the files a run would open, and open none"
    )
    args = parser.parse_args(argv, namespace=Args())
    roots = (args.claude_dir, args.codex_dir)
    found = [find(layout, root) for layout, root in zip(_LAYOUTS, roots, strict=True)]
    if args.dry_run:
        plans = [source.plan() for source in found]
        text = _json(plans) if args.format == "json" else plan_markdown(plans)
    else:
        reports = [collect(source) for source in found]
        text = _json(reports) if args.format == "json" else report_markdown(reports)
    _ = out.write(text)
    return 0


def _json(sources: Sequence[SourcePlan | SourceReport]) -> str:
    return json.dumps([asdict(source) for source in sources], ensure_ascii=False, indent=2) + "\n"


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], Path.home(), sys.stdout))
