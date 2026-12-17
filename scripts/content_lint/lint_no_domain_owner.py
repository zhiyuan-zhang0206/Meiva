#!/usr/bin/env python3
"""Forbid MetaHarness domain ``owner`` identifiers and paths in the repository.

Run: ``.venv/bin/python scripts/content_lint/lint_no_domain_owner.py [path ...]``
(defaults to the whole repo, git-tracked files only; an explicit path that does
not exist is an error (stderr + exit 1) rather than a silent no-op). Also run
automatically via pre-commit and in CI (``repo-language`` job next to
``lint_no_tailnet.py``).

## Why

The MetaHarness runtime, wire contracts, SQLite schemas, SDK/CLI surfaces, and
frontend have completed the ``owner -> host`` terminology cutover. Reintroducing
legacy domain ``owner`` symbols, routes, prefixes, env vars, or SQLite table
names silently recreates split vocabulary or stale contracts.

## What is scanned

Every git-tracked file (``git ls-files``), skipping binary / non-UTF-8 files and
frozen historical / immutable migration paths.

## Exemptions

- Frozen historical paths (never rewritten, never extended): ``docs/decisions/``,
  ``docs/history/``, ``docs/postmortems/``, ``docs/future/``, ``future/``,
  ``migrations/``, and ``deploy/lgtm/config/grafana/retired-alert-rules.json``.
- Non-domain ``owner`` terms are out of scope by pattern design: DOM/React
  (``ownerDocument``, ``useFoldOwner``, ``paintedByOwner``), POSIX permissions
  (``owner-only``, ``owner_uid``), schedule/session/PG concepts
  (``schedules.owner_agent_id``, ``schedules.owner_plugin``,
  ``agents_meta.runtime_owner``, ``local_owner_authority``,
  ``CodingSessionOwner``), ``PlacementLink`` v1 signed JSON ``"owner"`` key,
  and ``meizel`` / GitHub slug metadata.
- An inline or immediately-preceding ``# domain-owner-ok: <reason>`` comment
  with a non-empty reason, honoured only in the files ``_MARKER_PATHS`` lists:
  immutable SQLite migration code and its tests, and persisted formats (signed
  ``PlacementLink`` v1 payloads, the stored reply publication key, the legacy
  forward-resume table marker). A marker anywhere else exempts nothing, so a
  negative test for a removed name or a new compatibility fallback cannot
  re-enter the old vocabulary.

Error format ``file:line: <literal> | <line content>`` + non-zero exit.
"""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
from pathlib import Path

__all__ = ["main"]

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_REPO_ROOT))

# meiva:note
# What this script reads, once at its own process entry: the checkout's filesystem as a tree, the
# tracked names it scans, and the shared scan vocabulary that decides which of them to read.
# meiva:link scripts/docs/scripts.md
from meizel.api import (  # noqa: E402
    SourceTree,
    lint_common,
    source_tree,
    tracked_files,
)

# Token pieces keep this module free of literal banned strings when scanning itself.
_W = "owner"
_C = "Owner"
_U = "OWNER"

_GLOBAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"(?<![a-zA-Z0-9_]){_W}_(?:"
        r"runtime|local|sdk|turns?|inbox|authority|generation|node|model|schedule|"
        r"agent_number|remote_agent_numbers|native|agy|question|llm_usage|interrupt|"
        r"provider_writer|resume_provider|chat_attachments|agent_steps|"
        r"prior_chat_messages|directory_activity|boot|write|links|workspace|"
        r"attachments|definition|read_store|telemetry|snapshot|shells|status|"
        r"url|token_file|db|port|peer"
        r")[a-zA-Z0-9_]*"
    ),
    re.compile(
        rf"(?<![a-zA-Z0-9_])(?:"
        rf"node_{_W}_client|call_{_W}|live_{_W}_usage|live_node_{_W}s|"
        rf"local_agent_{_W}|agent_{_W}_peer|serve_{_W}|is_{_W}|native_{_W}[a-z_]*"
        r")(?![a-zA-Z0-9_])"
    ),
    re.compile(rf"(?<![a-zA-Z0-9_])(?:{_U}_SDK|MEIVA_{_U}_)[A-Z0-9_]*"),
    re.compile(rf"(?<![a-zA-Z0-9_-])/?{_W}-local(?![a-zA-Z0-9_-])"),
    # Prose names of host concepts: the word, a space or hyphen, then turn, local, SDK, daemon, ...
    re.compile(
        rf"(?<![a-zA-Z0-9_-]){_W}[- ](?:"
        r"turns?|local|sdk|daemon|nodes?|chat|harness|inbox|writer|runtime|machine|"
        r"repl(?:y|ies)|activity|usage|peer"
        r")(?![a-zA-Z0-9_])",
        re.IGNORECASE,
    ),
    re.compile(rf"(?<![a-zA-Z0-9_-]){_W}-(?:live|prior|doc):"),
    re.compile(rf"--{_W}-(?:url|token-file|config|home)(?![a-zA-Z0-9_-])"),
    re.compile(
        rf"(?<![a-zA-Z0-9_])(?:"
        rf"{_C}Local|{_C}Turn|{_C}Process|{_C}SDK|{_C}ExecAttachment|{_C}Facts|{_C}Wake|"
        rf"{_C}ChatQuote|{_C}Usage|{_C}TurnActivity|Call{_C}|NotCurrent{_C}|"
        rf"Stale{_C}Route|UnprovenFuture{_C}|Live{_C}|Native{_C}|{_C}WorkOutput|{_C}NativeStop|"
        rf"{_C}Handoff"
        r")[a-zA-Z0-9_]*"
    ),
)

# Wire/UI/host-invocation surfaces must not reintroduce PG/schedule-owner names.
_WIRE_UI_PREFIXES = (
    "ui/web/src/",
    "base/api_contracts/",
    "base/events/declarations/",
    "services/agent_runner/agent_host/invocation/",
)
_WIRE_UI_PATTERN = re.compile(
    rf"(?<![a-zA-Z0-9_])(?:{_W}_agent_id|{_W}_plugin|runtime_{_W})(?![a-zA-Z0-9_])"
)

_FROZEN_PATH_PREFIXES = (
    "docs/decisions/",
    "docs/history/",
    "docs/postmortems/",
    "docs/future/",
    "future/",
    "migrations/",
)
_FROZEN_EXACT_PATHS = frozenset({"deploy/lgtm/config/grafana/retired-alert-rules.json"})

# The only files where a `# domain-owner-ok: <reason>` comment exempts a line: immutable SQLite
# migration code and its tests, which must name the old tables to migrate old databases, and
# persisted formats whose bytes already spell the old word. A marker anywhere else exempts nothing.
_MARKER_PATHS = frozenset(
    {
        "base/db/sqlite/agent_migration.py",
        "base/db/sqlite/tests/test_agent_migration.py",
        "services/agent_runner/agent_host/invocation/host_runtime/host_db/tests/test_migration.py",
        "services/agent_runner/agent_host/invocation/tests/test_host_turn_interruption.py",
        # Signed meiva.placement.v1 links are stored; their signatures cover the "owner" key.
        "base/cluster/authority/peer_contract/placement.py",
        "base/cluster/authority/peer_contract/wire.py",
        # The reply publication key prefix is stored in agent_publications.
        "services/agent_runner/agent_host/invocation/host_turn_store.py",
        # A dormant agent.db may still hold the legacy forward-resume table as session evidence.
        "services/agent_runner/agent_host/invocation/host_runtime/resume.py",
        # The public meiva.schedules field names the host capability service mirrors.
        "services/agent_runner/agent_host/invocation/host_runtime/capabilities/decisions.py",
        "services/agent_runner/agent_host/invocation/host_runtime/capabilities/tests/child_schedules.py",
        "services/agent_runner/agent_host/invocation/host_runtime/capabilities/tests/test_decisions.py",
        # The cutover step that renames the pre-rename host-local token file on disk.
        "services/agent_runner/host_deploy/node_deploy.py",
        # Rolling-deploy fallbacks retired once every host runs the renamed release.
        "services/agent_runner/agent_host/invocation/host_runtime/interactions/runtime_overrides.py",
        "services/agent_runner/agent_host/invocation/host_runtime/tests/test_runtime_overrides.py",
    }
)

_PY_OPT_OUT_RE = re.compile(r"^#\s*domain-owner-ok:\s*\S")


def _is_frozen_path(rel_path: str) -> bool:
    return rel_path in _FROZEN_EXACT_PATHS or any(
        rel_path.startswith(prefix) for prefix in _FROZEN_PATH_PREFIXES
    )


def _patterns_for_path(rel_path: str) -> tuple[re.Pattern[str], ...]:
    if any(rel_path.startswith(prefix) for prefix in _WIRE_UI_PREFIXES):
        return (*_GLOBAL_PATTERNS, _WIRE_UI_PATTERN)
    return _GLOBAL_PATTERNS


def _statement_spans(text: str) -> dict[int, int]:
    """Map starting lineno -> end_lineno for Python statements and expressions."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}
    spans: dict[int, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.stmt, ast.expr)) and node.end_lineno is not None:
            prev = spans.get(node.lineno, node.lineno)
            if node.end_lineno > prev:
                spans[node.lineno] = node.end_lineno
    return spans


def _python_exempt_lines(text: str, lines: list[str]) -> set[int]:
    """Return 1-based line numbers exempted by real Python comment markers."""
    exempt: set[int] = set()
    spans = _statement_spans(text)
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, IndentationError):
        return exempt
    for tok in tokens:
        if tok.type != tokenize.COMMENT or not _PY_OPT_OUT_RE.match(tok.string):
            continue
        lineno, col = tok.start
        exempt.add(lineno)
        if not lines[lineno - 1][:col].strip():
            target = lineno + 1
            end_lineno = spans.get(target, target)
            exempt.update(range(target, end_lineno + 1))
    return exempt


def _scan_file(tree: SourceTree, rel_path: str) -> list[tuple[int, str, str]]:
    """Return violations [(lineno, literal, line_stripped), ...]."""
    if _is_frozen_path(rel_path):
        return []
    text = lint_common.read_utf8_text(tree, tree.root / rel_path)
    if text is None:
        return []
    lines = text.splitlines()
    exempt = _python_exempt_lines(text, lines) if rel_path in _MARKER_PATHS else set[int]()
    patterns = _patterns_for_path(rel_path)
    violations: list[tuple[int, str, str]] = []
    for lineno, line in enumerate(lines, start=1):
        if lineno in exempt:
            continue
        for pattern in patterns:
            match = pattern.search(line)
            if match is not None:
                violations.append((lineno, match.group(0), line.strip()))
                break
    return violations


def main(argv: list[str], *, repo_root: Path = _REPO_ROOT) -> int:
    """Scan content under repo_root; standalone invocation uses this checkout."""
    tree = source_tree(repo_root)
    argv, only = lint_common.split_only(argv)
    scope = lint_common.changed_scope(tree, only)
    if argv:
        scan, missing = lint_common.resolve_targets(tree, argv)
        if missing:
            print(f"error: target path(s) not found: {', '.join(missing)}", file=sys.stderr)
            return 1
    elif scope is not None:
        scan = sorted(scope)
    else:
        scan = tracked_files(repo_root)

    total = 0
    for rel in scan:
        if rel.startswith(".git/"):
            continue
        for lineno, literal, content in _scan_file(tree, rel):
            total += 1
            print(f"{rel}:{lineno}: {literal} | {content}")

    if total:
        print(
            "\nDomain `owner` identifier found in the repo. MetaHarness host, wire, SQLite, "
            "and CLI/SDK layers use `host` terminology instead. Rename the identifier to `host`, "
            "A `# domain-owner-ok: <reason>` comment exempts a line only in the immutable SQLite "
            "migration and persisted-format files listed in _MARKER_PATHS. "
            "See scripts/content_lint/lint_no_domain_owner.py.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
