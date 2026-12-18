"""Standard-library interception and local loguru sinks."""

from __future__ import annotations

import contextlib
import datetime
import json
import logging
import sys
import traceback
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Protocol, TextIO

import loguru
from loguru import logger

from base.log.diagnose import disable_frame_variable_rendering
from base.log.redaction import install_log_redaction


class StdlibInterceptHandler(logging.Handler):
    """Route stdlib logging through loguru so every `_log = logging.getLogger(...)`
    callsite in the codebase lands in the loguru sinks (stderr / file / the unified stream)
    without per-file rewrites.

    Many services (`services/agent_runner/agent_ops/daemon.py`, `gateway/app.py`, etc.) use
    stdlib `logging.getLogger(__name__)` for historical reasons. Without
    this handler their INFO/WARNING/ERROR lines reach stderr only and never
    reach the unified event stream that loguru's `_event_sink` feeds. The
    handler is installed by every `init_*` entry point below; the
    intercepted records carry whatever `extra` (e.g. agent_id) the calling
    process has bound on the loguru singleton via `logger.configure(...)`.

    Reference: this is the standard pattern documented in loguru's README
    ("Entirely compatible with standard logging").
    """

    def emit(self, record: logging.LogRecord) -> None:
        # Never raise out of emit: stdlib `logging.Handler.handle` has no
        # try/except around the call, so an exception here propagates into
        # the logger's caller and can kill it. That is not hypothetical —
        # im_bridge's SSE reconnect path died exactly this way (#1862): a
        # log call with a `%d` placeholder fed a str argument raised
        # TypeError inside emit, and the subscribing coroutine went down
        # with it. `handleError` is the stdlib's own convention for a
        # failing handler (prints the traceback to stderr).
        try:
            try:
                level = logger.level(record.levelname).name
            except ValueError:
                level = record.levelno

            # Walk the call stack so the loguru record reports the original
            # caller's filename + lineno, not this shim's. We start at depth 6
            # (the conventional offset for stdlib logging -> handler.emit
            # invocation) and skip past any further frames still inside the
            # stdlib `logging` module. Depth 6 is a convention, not a
            # guarantee — a non-standard call chain can sit shallower, and
            # sys._getframe then raises ValueError (handled: the record is
            # logged without the stack walk).
            try:
                frame: FrameType | None = sys._getframe(6)
            except ValueError:
                frame = None
            depth = 6
            while frame and frame.f_code.co_filename == logging.__file__:
                frame = frame.f_back
                depth += 1

            logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())
        except Exception:
            self.handleError(record)


# Top-level logger names for our own code. `install_stdlib_intercept` raises
# these back to DEBUG so a controller's
# `_log.debug(...)` (e.g. `ops.controllers.respawn`'s gateway-health
# deferral line, #1126) reaches the file sink instead of being dropped at
# the root INFO floor. Every dotted child (`ops.controllers.respawn` under
# `ops`) inherits the DEBUG level via stdlib's own ancestor lookup
# (`Logger.getEffectiveLevel`) — nothing to register per-module. Third-party
# libraries (httpx / psycopg / urllib3 / langchain / uvicorn / ...) are
# deliberately absent, so their un-audited DEBUG volume stays behind the
# root floor; see `install_stdlib_intercept`.
FIRST_PARTY_LOGGER_NAMES = (
    "ops",
    "services",
    "base",
    "gateway",
    "agent",
    "meiva_builtins",
)


# langchain-google-genai's `_parse_chat_history` substitutes an empty text part
# and logs one of two WARNING variants for every AI message whose content
# converts to no Gemini parts:
#
#   AI message at index N converted to no Gemini parts; using an empty text part.
#   AI message at index N converted to no Gemini parts after all M content
#   block(s) were dropped; using an empty text part.
#
# They fire again on every later conversion of a history containing such a
# message, so one benign substitution becomes a per-turn flood — a single
# long-context agent wrote 2,072 of these records into the file sink and the
# event stream in one day (2026-09-13, #3317).
_GENAI_LOGGER_NAME = "langchain_google_genai"
_GENAI_EMPTY_PARTS_MARKER = "converted to no Gemini parts"


class GenaiEmptyPartsWarningFilter(logging.Filter):
    """Drop those two `_parse_chat_history` warnings, and only those (#3317).

    Nothing is lost: the record announces a substitution the library performs
    itself (the empty text part). Gating the whole `langchain_google_genai`
    logger to ERROR — the `psycopg.pool` treatment — was rejected because it
    also hides this library's real warnings, e.g. the "cannot be represented as
    a Gemini part" per-block record the flood variant comes with.

    Attached to the root intercept handler rather than to the library's logger:
    a logger's filters apply only to records logged through that exact logger,
    while a handler's filters run for every record on its way into loguru —
    i.e. for every sub-logger the library emits under. `record.msg` (the raw
    format string) is matched instead of `record.getMessage()`, whose
    %-formatting can raise and would then throw into the logging call site
    (see `StdlibInterceptHandler.emit`).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != _GENAI_LOGGER_NAME and not record.name.startswith(
            f"{_GENAI_LOGGER_NAME}."
        ):
            return True
        return not (isinstance(record.msg, str) and _GENAI_EMPTY_PARTS_MARKER in record.msg)


HTTP_CLIENT_LOGGER_NAMES = ("httpx", "httpcore")


def install_stdlib_intercept() -> None:
    """Install the intercept handler on the root logger. Idempotent — the
    `init_*` functions can call it on every startup; we replace the
    handler list rather than appending, so reinit doesn't accumulate.

    The handler also carries the one targeted record filter this file needs
    (`GenaiEmptyPartsWarningFilter`, #3317).

    Level INFO is the floor for everyone — it keeps third-party DEBUG spam
    (httpx / psycopg / urllib3) out without an extra filter, matching
    `add_event_sink`'s own threshold. `FIRST_PARTY_LOGGER_NAMES` then
    raises that floor back to DEBUG for our own code only, so a controller's
    or daemon's `_log.debug(...)` still reaches the file sink (which is
    itself level=DEBUG — see `add_file_sink`) the way a native
    `from base.log import logger; logger.debug(...)` call always has.
    Before this, EVERY stdlib DEBUG record was dropped at the root before
    reaching loguru at all — #1126: 68 days of `restarter.log` had zero
    occurrences of a line that fires every time the respawn controller's
    gateway-health gate defers a restart.
    """
    intercept_handler = StdlibInterceptHandler()
    # #3317: the langchain-google-genai 'no Gemini parts' chatter is dropped at
    # this stdlib→loguru boundary — see `GenaiEmptyPartsWarningFilter`.
    intercept_handler.addFilter(GenaiEmptyPartsWarningFilter())
    logging.basicConfig(handlers=[intercept_handler], level=logging.INFO, force=True)

    for _name in FIRST_PARTY_LOGGER_NAMES:
        logging.getLogger(_name).setLevel(logging.DEBUG)

    # A prior default Uvicorn config installs child and parent handlers,
    # disables their propagation, and changes levels. Clear that configuration
    # too: otherwise uvicorn.error bypasses this root intercept or drops ERROR
    # records before they reach it. The gateway passes log_config=None, but init
    # must be idempotent in a process whose logging was configured before it
    # started (#970).
    for uvicorn_logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(uvicorn_logger_name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
        uvicorn_logger.setLevel(logging.NOTSET)

    # uvicorn.access logs one INFO line per HTTP request — with the gateway's
    # uvicorn.run(log_config=None) those would flood the file sink and the
    # event stream (a busy gateway emits thousands/day). Gate to WARNING:
    # only abnormal access records survive. uvicorn.error inherits the root
    # INFO floor — that logger carries startup
    # lines AND the unhandled-ASGI-exception tracebacks #970 exists to
    # capture ("Exception in ASGI application ..." with the full stack).
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

    # httpx logs one INFO line per request and httpcore its connection chatter: 93% of a host's
    # stderr file was `HTTP Request: POST .../host-local/host-sync` (company-air, 2026-12-18).
    # Gate both to WARNING, like uvicorn.access.
    for http_client_logger_name in HTTP_CLIENT_LOGGER_NAMES:
        logging.getLogger(http_client_logger_name).setLevel(logging.WARNING)


# Human-readable format — agent_id helps distinguish when
# multiple agents run concurrently. `{extra[agent_id]:>3}` is
# right-aligned 3 chars — IDs up to 3 digits stay column-aligned,
# 4+ digits expand automatically.
HUMAN_FORMAT = (
    "<green>{time:HH:mm:ss.SSS}</green> "
    "<level>{level: <5}</level> "
    "<cyan>a={extra[agent_id]:>3}</cyan> "
    "{message}"
)


# meiva:note
# Install the process-wide redaction patcher and disable frame-variable rendering on every
# registered loguru handler, including loguru's default stderr handler 0 in a process that has
# neither run `prepare_process_logging` nor opened a sink via `add_sink` (such as an external
# harness tool subprocess running `python -c "import meiva; ..."`, task #6594). Idempotent:
# existing handlers keep their sink, format, level, filter and colorize settings, and caller
# `extra` bindings stay intact.
def guard_default_logging() -> None:
    install_log_redaction()
    _ = disable_frame_variable_rendering()


# meiva:note
# The process-wide redaction patcher and frame-variable guard are installed here, at the one funnel
# every loguru sink in this codebase passes through, so no process has to remember them: a unit
# that opens its own stderr sink (`pty_sessions`, the MCP daemon) gets the same masked
# record as one that goes through `start_process_logging`. Idempotent, and skipping it is not an
# option any caller has.
def add_sink(
    sink: TextIO | Path | Callable[..., None] | logging.Handler | str,
    /,
    **kwargs: object,
) -> int:
    """`logger.add(sink, ...)` with `diagnose` forced off.

    Every loguru sink in this codebase is registered through this helper; its
    one `logger.add` passes a literal `diagnose=False`, which
    `scripts/lint/diagnostics/logger_add_diagnose.py` (a pre-commit hook) requires of
    every non-test `logger.add(...)` call. loguru's own default is
    `diagnose=True`: on a formatted exception it renders every
    local variable's value from every frame of the traceback into the sink's
    output — not just the traceback text. A release-executor failure captured a
    `RoleSecret` in a stack frame, and `logger.opt(exception=exc)` printed that
    secret's plaintext password to stderr (systemd journal) and to the
    `release-executor.log` file sink (2026-09, PR #3479 review, P1); a
    `psycopg.connect(dsn)` failure logged via `logger.exception(...)` leaks a
    password-bearing DSN the same way. `backtrace` (how many stack frames are
    shown — never their values) carries no secret-leak risk on its own and is
    left at loguru's default.

    Raises if a caller explicitly asks for `diagnose=True` — that request is
    never honored, so failing loud beats a silently-ignored kwarg.
    """
    guard_default_logging()
    if kwargs.pop("diagnose", False):
        raise ValueError(
            "diagnose=True is forbidden on log sinks: it renders local variable "
            "values (including secrets) into exception output"
        )
    add: Callable[..., int] = logger.add
    return add(sink, diagnose=False, **kwargs)


FILE_SINK_SIZE_LIMIT = 100 * 1024 * 1024


def _file_ctime(path: Path) -> float:
    return path.stat().st_ctime


class _LogMessage(Protocol):
    @property
    def record(self) -> Mapping[str, datetime.datetime]: ...


def rotate_by_size_or_day(
    message: _LogMessage, file: TextIO, *, ctime_of: Callable[[Path], float] = _file_ctime
) -> bool:
    """Rotation predicate for the JSONL file sink (Task #434): rotate when
    the file crosses the 100 MB ceiling OR when the message's date moves past
    the file's creation date.

    A pure size rotation lets a long-lived active file hold weeks of history
    (a 6+ week `agent-{N}.log` made a 6/10-11 PgListener flood read as a
    "last-24h" warning, task #426). A pure time rotation would let a chatty
    file balloon past the old ceiling. This keeps both bounds.

    The time half is anchored on the FILE's own ctime (via `file.name`, the
    current base path), not on per-process state — so the kernel and exec
    processes sharing `agent-{N}.log` evaluate the SAME decision instead of
    drifting apart. The rename race itself (one process writing while the
    other rotates) is unchanged from the pure-size design and stays accepted:
    the window is a single write and the lines land in the rotated file.

    The day boundary is UTC midnight, not the host's local midnight (tz
    audit, 2026-08, PR-6): the record's own tzinfo used to decide this
    (`message.record["time"].tzinfo`, which loguru stamps from the machine's
    local zone) made the split point drift per host — a Beijing gateway and
    a Pacific agent-runner rotated their files ~15-16 hours apart for what is
    otherwise the same calendar day everywhere else in this codebase. This
    shifts existing clusters' logfile split points to UTC midnight — ops-
    visible, but only at the moment a file happens to rotate.
    """
    with contextlib.suppress(OSError, ValueError):
        file.seek(0, 2)
        if file.tell() > FILE_SINK_SIZE_LIMIT:
            return True
    try:
        created = datetime.datetime.fromtimestamp(ctime_of(Path(file.name)), tz=datetime.UTC).date()
    except (OSError, ValueError, TypeError):
        return False
    return message.record["time"].astimezone(datetime.UTC).date() > created


def add_file_sink(path: Path) -> int:
    """Add a JSONL file sink (`serialize=True` makes loguru serialize
    the entire record into a single JSON line — for jq / programmatic
    consumption), rotating at 100 MB or once per day and keeping 7 days.

    Unbounded, these files only grow: a long-lived `gateway.log` reached
    ~900 MB with nothing to reclaim it, and a busy `agent-{N}.log` ~190 MB.

    `enqueue=False` (loguru's default) is deliberate. loguru's documented
    answer for a sink shared by several processes is `enqueue=True`, but that
    queue allocates a POSIX semaphore which a force-killed process leaks
    permanently — and agents are SIGKILLed routinely. Enough leaks exhaust
    `kern.posix.sem.max`, after which every new agent dies at startup with
    errno 28.

    `agent-{N}.log` is the one file several processes share (the exec
    subprocesses of agent N — see `init_subprocess_logger`). Each holds its
    own handler and evaluates rotation independently, so a rotation racing
    another process's write can land its next lines in the just-rotated file
    instead of the fresh one. Accepted rather than fixed: the window is a
    single write, the lines are still on disk in the rotated file — whereas
    no rotation fills the disk for certain. The daily half of the rotation
    predicate is anchored on the file's own ctime so both processes agree
    on when the day flips (see `rotate_by_size_or_day`).
    """
    return _add_owner_only_file_sink(
        path,
        serialize=True,
        level="DEBUG",
        rotation=rotate_by_size_or_day,
        retention="7 days",
    )


def _add_owner_only_file_sink(path: Path, **kwargs: object) -> int:
    # Audit round-2 up-security-trust P1-1: log files carry full agent exec
    # output (including anything an agent printed), so they are owner-only —
    # dir 0700 + file 0600. `logger.add` creates the file with umask-derived
    # perms, so chmod both after; rotation re-creates the file under the same
    # dir, which stays 0700 (the file itself is re-tightened on the next
    # process start).
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        path.parent.chmod(0o700)
    sink_id = add_sink(path, **kwargs)
    with contextlib.suppress(OSError):
        path.chmod(0o600)
    return sink_id


# meiva:note
# The flat JSON-lines file: one object per line whose keys a reader greps and `jq`s without knowing
# loguru's record layout. `serialize=True` nests the record under `record` with loguru's own
# names; this format keeps only what a reader needs and names it once.
FLAT_JSON_RECORD_KEYS = ("ts", "pid", "level", "logger", "msg")
# meiva:note
# Optional keys and the `extra` binding each one reads; a key is absent from a line whose record
# has no such binding. The `-` agent sentinel (`logger.configure(extra={"agent_id": "-"})`) means
# no agent.
FLAT_JSON_OPTIONAL_KEYS: Mapping[str, str] = {
    "agent": "agent_id",
    "inbox_id": "inbox_id",
    "trace_id": "trace_id",
}
_NO_AGENT = "-"


@dataclass(frozen=True, slots=True)
class RotationPolicy:
    """Size rotation with two bounds on the rotated files: how many are kept and how old they get.

    Both bounds are applied when the file rotates (loguru runs retention then), so a quiet file
    keeps an old rotated sibling until its next rotation.
    """

    size_bytes: int
    keep: int
    max_age: datetime.timedelta

    def __post_init__(self) -> None:
        if self.size_bytes < 1 or self.keep < 0 or self.max_age <= datetime.timedelta(0):
            raise ValueError(f"invalid rotation policy: {self!r}")


def rotated_files_to_remove(mtimes: Mapping[str, float], *, policy: RotationPolicy) -> list[str]:
    """The rotated files `policy` removes, given each one's modification time.

    Ages count back from the newest file, the one just rotated, whose last write is the moment of
    rotation: a file older than `max_age` goes; of the rest, only the `keep` newest stay.
    """
    if not mtimes:
        return []
    oldest = max(mtimes.values()) - policy.max_age.total_seconds()
    expired = [path for path, mtime in mtimes.items() if mtime <= oldest]
    fresh = sorted(
        (path for path, mtime in mtimes.items() if mtime > oldest),
        key=lambda path: (-mtimes[path], path),
    )
    return sorted(expired) + fresh[policy.keep :]


def _retention(policy: RotationPolicy) -> Callable[[list[str]], None]:
    def remove(files: list[str]) -> None:
        mtimes: dict[str, float] = {}
        for file in files:
            with contextlib.suppress(FileNotFoundError):
                mtimes[file] = Path(file).stat().st_mtime
        for file in rotated_files_to_remove(mtimes, policy=policy):
            with contextlib.suppress(FileNotFoundError):
                Path(file).unlink()

    return remove


def _utc_timestamp(moment: datetime.datetime) -> str:
    utc = moment.astimezone(datetime.UTC)
    return f"{utc:%Y-%m-%dT%H:%M:%S}.{utc.microsecond // 1000:03d}Z"


def _check_flat_fields(fields: Mapping[str, str | None]) -> None:
    clash = (set(FLAT_JSON_RECORD_KEYS) | set(FLAT_JSON_OPTIONAL_KEYS) | {"exc"}) & set(fields)
    if clash:
        raise ValueError(f"flat JSON fields reuse record keys: {sorted(clash)}")


def flat_json_line(record: loguru.Record, fields: Mapping[str, str | None]) -> str:
    """One loguru record as one flat JSON object (no trailing newline).

    `fields` are the process's constant keys, placed after `pid`. `exc` carries the formatted
    traceback when the record has an exception attached; stdlib's `traceback` formats it and never
    renders frame variables, like `add_sink`'s `diagnose=False`.
    """
    line: dict[str, object] = {
        "ts": _utc_timestamp(record["time"]),
        "pid": record["process"].id,
        **fields,
        "level": record["level"].name,
        "logger": record["name"],
        "msg": record["message"],
    }
    extra = record["extra"]
    for key, binding in FLAT_JSON_OPTIONAL_KEYS.items():
        value: object = extra.get(binding)
        if value is not None and not (key == "agent" and value == _NO_AGENT):
            line[key] = str(value)
    exception = record["exception"]
    if exception is not None and exception.type is not None:
        line["exc"] = "".join(
            traceback.format_exception(exception.type, exception.value, exception.traceback)
        )
    return json.dumps(line, ensure_ascii=False)


def _loguru_template(text: str) -> str:
    # meiva:note
    # loguru treats a callable format's return value as a template: it strips `<tag>` markup and
    # then calls `format_map`. JSON keeps `<` only inside strings, where `\u003c` decodes to the
    # same character, and doubled braces survive `format_map` as single ones, so the line written
    # is exactly the JSON `flat_json_line` returned.
    return text.replace("<", "\\u003c").replace("{", "{{").replace("}", "}}") + "\n"


def add_flat_json_sink(
    path: Path, *, fields: Mapping[str, str | None], rotation: RotationPolicy
) -> int:
    """Add a flat JSON-lines file sink (`flat_json_line`) at DEBUG, rotated by `rotation`.

    Owner-only like `add_file_sink`, and registered through `add_sink`, so redaction and
    `diagnose=False` apply. One process writes the file: its rotation is not coordinated with
    another writer.
    """
    constant = dict(fields)
    _check_flat_fields(constant)

    def template(record: loguru.Record) -> str:
        return _loguru_template(flat_json_line(record, constant))

    return _add_owner_only_file_sink(
        path,
        format=template,
        level="DEBUG",
        rotation=rotation.size_bytes,
        retention=_retention(rotation),
    )
