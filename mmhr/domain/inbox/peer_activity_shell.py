"""Decode shell argv and inline Python recorded by the harnesses on this Host."""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable, Iterator
from itertools import islice
from typing import Literal

from pydantic import JsonValue, TypeAdapter, ValidationError

type ShellKind = Literal["effect", "verification", "routine", "other", "unknown"]

_JSON: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)
_SHELLS = frozenset({"bash", "zsh", "sh", "dash", "ksh"})
_WRAPPER_DEPTH = 4
_SEPARATOR = frozenset(";&|\n")
_PYTHON = re.compile(
    r"""(?:^|[;&|\n]\s*|\$\()\s*(?:(?:env\s+|nice\s+(?:-n\s+\d+\s+)?|uv\s+run\s+)|"""
    r"""[A-Za-z_][A-Za-z_0-9]*=[^\s]+\s+)*"""
    r"""(?:["']?\$(?:MEIVA_PYTHON|\{MEIVA_PYTHON\})["']?|(?:[^\s]*/)?python[0-9.]*)\s+"""
)
_HEREDOC = re.compile(r"""\s*(?:-\s+)?<<-?\s*['"]?([A-Za-z]\w*)['"]?[^\n]*\n""")
_WRITE = frozenset(
    {"cp", "mv", "rm", "mkdir", "touch", "install", "tee", "chmod", "ln", "truncate"}
)
_VERIFY = frozenset(
    {
        "rg",
        "grep",
        "cat",
        "sed",
        "awk",
        "diff",
        "cmp",
        "sort",
        "wc",
        "jq",
        "stat",
        "file",
        "readlink",
        "realpath",
        "pytest",
        "ruff",
        "basedpyright",
        "shellcheck",
    }
)
_ROUTINE = frozenset(
    {
        "cd",
        "ls",
        "pwd",
        "date",
        "sleep",
        "true",
        "echo",
        "printf",
        "head",
        "tail",
        "ps",
        "uptime",
        "hostname",
        "whoami",
        "which",
        "command",
        "test",
        "[",
        "set",
        "export",
    }
)
_GIT_EFFECTS = frozenset({"add", "commit", "merge", "push", "apply", "rebase", "stash", "checkout"})
_GIT_READS = frozenset(
    {"status", "log", "rev-parse", "branch", "worktree", "remote", "tag", "ls-files"}
)
# These strings classify recorded paths. They are never opened or used for temporary storage.
_TMP = ("/tmp/", "/private/tmp/", "$TMPDIR/", "${TMPDIR}/")  # noqa: S108
_FILTERS = frozenset({"jq", "sed", "awk", "grep", "rg", "wc", "sort", "head", "tail", "cut", "tr"})
_SQL_WRITE = re.compile(r"\b(?:insert|update|delete|replace|create|drop|alter|vacuum)\b", re.I)
_GH_READ_FLAGS = frozenset({"--paginate", "--include", "--cache", "--silent"})


def _tokens(command: str) -> shlex.shlex:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    return lexer


def _arguments(payload: str, keys: tuple[str, ...]) -> JsonValue:
    if not payload.lstrip().startswith(("{", "[")):
        return payload.strip()
    try:
        value = _JSON.validate_json(payload)
    except ValidationError:
        return None
    if isinstance(value, dict):
        return next((value[key] for key in keys if key in value), None)
    return value


def argument_text(payload: str, *keys: str) -> str:
    value = _arguments(payload, keys)
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return shlex.join(item for item in value if isinstance(item, str))
    return ""


def _wrapped_shell(command: str) -> str | None:
    try:
        words = tuple(islice(_tokens(command), 3))
    except ValueError:
        return None
    if len(words) != 3 or words[0].rsplit("/", 1)[-1] not in _SHELLS:
        return None
    options = words[1]
    return words[2] if re.fullmatch(r"-[il]*c[il]*", options) else None


def shell_command(payload: str) -> str:
    command = argument_text(
        payload, "command", "cmd", "CommandLine", "commandLine", "argv", "args", "input"
    )
    for _ in range(_WRAPPER_DEPTH):
        inner = _wrapped_shell(command)
        if inner is None:
            break
        command = inner
    return command


def _inline_python(words: Iterable[str]) -> str:
    args = iter(words)
    for option in args:
        if option == "-c":
            return next(args, "")
        if option.startswith("-c") and len(option) > 2:
            return option[2:]
        if not option.startswith("-") or option == "-":
            break
    return ""


def _python_source(suffix: str) -> str:
    heredoc = _HEREDOC.match(suffix)
    if heredoc:
        body = suffix[heredoc.end() :]
        delimiter = re.search(rf"(?m)^[ \t]*{re.escape(heredoc[1])}[ \t]*$", body)
        return body[: delimiter.start()] if delimiter else ""
    try:
        return _inline_python(_tokens(suffix))
    except ValueError:
        return ""


def python_sources(command: str) -> Iterator[str]:
    for python in _PYTHON.finditer(command):
        if source := _python_source(command[python.end() :]):
            yield source


def _segments(command: str) -> Iterator[tuple[list[str], bool]]:
    words: list[str] = []
    piped = False
    for token in _tokens(command):
        if token and set(token) <= _SEPARATOR:
            if words:
                yield words, piped
                words = []
            piped = token.strip() == "|"
        else:
            words.append(token)
    if words:
        yield words, piped


def _git_kind(args: list[str]) -> ShellKind:
    index = 2 if args[:1] == ["-C"] else 0
    verb = args[index] if index < len(args) else ""
    if verb in _GIT_EFFECTS:
        return "effect"
    if verb in _GIT_READS:
        return "routine"
    return "verification" if verb else "other"


def _gh_kind(args: list[str]) -> ShellKind:
    subcommand = tuple(args[:2])
    if subcommand in {("pr", "merge"), ("pr", "create"), ("pr", "edit"), ("run", "rerun")}:
        return "effect"
    if subcommand in {
        ("pr", "view"),
        ("pr", "checks"),
        ("pr", "status"),
        ("run", "view"),
        ("run", "list"),
        ("pr", "list"),
    }:
        return "routine"
    if args[:1] == ["api"]:
        return _gh_api_kind(args[1:])
    return "verification"


def _gh_api_kind(args: list[str]) -> ShellKind:
    flags = {arg.split("=", 1)[0] for arg in args if arg.startswith("-")}
    if flags.intersection({"-F", "-f", "--field", "--raw-field", "--input"}):
        return "effect"
    for index, arg in enumerate(args):
        if arg in {"-X", "--method"} and index + 1 < len(args):
            return "routine" if args[index + 1].upper() in {"GET", "HEAD"} else "effect"
        if arg.startswith("--method="):
            return "routine" if arg.partition("=")[2].upper() in {"GET", "HEAD"} else "effect"
    if flags <= _GH_READ_FLAGS:
        return "routine"
    return "verification"


def _sqlite_kind(args: list[str]) -> ShellKind:
    if "-readonly" in args:
        return "verification"
    sql = args[-1] if len(args) >= 2 else ""
    if sql.startswith(".") and not sql.startswith((".schema", ".tables", ".indexes")):
        return "other"
    if _SQL_WRITE.search(sql):
        return "effect"
    return "verification" if sql or args else "other"


def _writes_file(program: str, args: list[str]) -> bool:
    if program in _WRITE:
        candidates = [arg for arg in args if not arg.startswith("-")]
        return bool(candidates and not candidates[-1].startswith(_TMP))
    if program == "find":
        return "-delete" in args
    return False


def _strip_command_prefix(words: list[str]) -> list[str]:
    while len(words) > 1:
        if re.fullmatch(r"[A-Za-z_]\w*=.*", words[0]) or words[0] == "env":
            words = words[1:]
        elif words[:2] == ["uv", "run"]:
            words = words[2:]
        elif words[:2] == ["nice", "-n"] and len(words) > 3:
            words = words[3:]
        else:
            break
    return words


def _command_kind(words: list[str]) -> ShellKind:
    command = _strip_command_prefix(words)
    if not command:
        return "other"
    program = command[0].rsplit("/", 1)[-1]
    args = command[1:]
    if re.fullmatch(r"python[0-9.]*", program) and tuple(args[:2]) in {
        ("-m", "pytest"),
        ("-m", "meizel"),
    }:
        return "verification"
    if program == "git":
        return _git_kind(args)
    if program == "gh":
        return _gh_kind(args)
    if _writes_file(program, args):
        return "effect"
    if program == "sqlite3":
        return _sqlite_kind(args)
    if program in _VERIFY or program == "find":
        return "verification"
    if program in _ROUTINE or program in _WRITE:
        return "routine"
    return "other"


def _pipeline_kinds(command: str) -> Iterator[ShellKind]:
    previous: ShellKind | None = None
    for words, piped in _segments(command):
        # Filtering a status result does not make the pipeline a verification action.
        kind = (
            "routine"
            if piped and previous == "routine" and words[0] in _FILTERS
            else _command_kind(words)
        )
        yield kind
        previous = kind


def shell_kind(command: str) -> ShellKind:
    try:
        kinds = set(_pipeline_kinds(command))
    except ValueError:
        return "unknown"
    if "effect" in kinds:
        return "effect"
    if "verification" in kinds:
        return "verification"
    if "other" in kinds:
        return "other"
    return "routine" if kinds else "unknown"
