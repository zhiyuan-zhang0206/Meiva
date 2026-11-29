# meiva:note
# The window's one connection to its hosts and the one log it keeps. Every command goes to a host
# through the operator's own `ssh`, found on the PATH the process was started with; every line
# the hosts print, and every line the window says, is redacted and written to both the console
# and an owner-only log for an executed window.
# meiva:link cli/docs/fleet-update.md

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from subprocess import PIPE, STDOUT
from threading import Lock
from typing import IO, Protocol, TextIO

from .plan.host_commands import login_shell
from .plan.host_failures import HostFailure
from .plan.operation import OperationIdentity, shell_exports
from .plan.redaction import redact

_MAX_PARALLEL = 8
_HELD_SSH_CLOSE_S = 10


# meiva:note
# A window step that cannot complete. The half that starts hosts and the half that verifies them
# raise and catch the same class.
class FailedError(RuntimeError):
    pass


# meiva:note
# A window that refused before touching anything. The caller exits 2 for it, as against 1 for a
# failure after the first effect.
class RefusedError(FailedError):
    pass


# meiva:note
# How often the window looks again while it waits: the roster until every host agrees.
# meiva:note
# The lines of a text stream. `Popen` types the stream's text as `Any` when `stdin` is chosen by a
# conditional; a parameter typed `IO[str]` takes it without naming the `Any`.
def _text_lines(stream: IO[str]) -> Iterator[str]:
    yield from stream


@dataclass(frozen=True)
class Pacing:
    roster_poll_s: float = 5.0


# meiva:note
# The clock a window measures its waits with: the roster window is the only one, and it is spent as
# a started instant, a poll interval and a sleep between polls. This is the module's own port rather
# than `base.clock.Timers` because nothing here imports application code (a window runs from a bare
# operator checkout); the entry point wraps the process clock and a test hands in a counter.
class Timers(Protocol):
    def monotonic(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class _Timed:
    def __init__(self, session: Session, step: str) -> None:
        self._session = session
        self._step = step
        self._started = 0.0

    def __enter__(self) -> None:
        self._started = self._session.timers.monotonic()

    def __exit__(self, *exc: object) -> None:
        elapsed = self._session.timers.monotonic() - self._started
        self._session.say(f"timing: {self._step} {elapsed:.1f}s")


class Session:
    def __init__(
        self,
        *,
        log_dir: Path,
        half: str,
        dry_run: bool,
        repo: Path,
        env: Mapping[str, str],
        now: datetime,
        pacing: Pacing,
        timers: Timers,
        operation: OperationIdentity,
    ) -> None:
        self.dry_run = dry_run
        # meiva:note
        # The identity every command below carries (`plan/operation.py`). Held here because
        # `run` is the one place a host script leaves this process, so stamping it once covers
        # the probes, the stops, the switches and the starts alike — a per-builder parameter
        # would leave the first command that forgot it unattributed (task #6024).
        self.operation = operation
        self.repo = repo
        self.env = env
        self.pacing = pacing
        self.now = now
        self.timers = timers
        self.stamp = f"{now:%Y%m%dT%H%M%S}"
        self.os: dict[str, str] = {}
        self.deferred: dict[str, HostFailure] = {}
        self._lock = Lock()
        self._log: TextIO | None = None
        if not dry_run:
            log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = log_dir / f"{now:%Y%m%dT%H%M%S.%fZ}-{half}.log"
            self._log = os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w")
            self.say(f"log: {path}")

    def close(self) -> None:
        if self._log is not None:
            self._log.close()

    def say(self, line: str) -> None:
        line = redact(line)
        with self._lock:
            print(line, flush=True)
            if self._log is not None:
                _ = self._log.write(line + "\n")
                self._log.flush()

    # meiva:note
    # Run one wave of independent host work concurrently, waiting for every task in the wave to
    # finish before returning its outcome in `items` order so no remote stop, sync or start is
    # orphaned when a sibling fails. Dry runs stay single-threaded so the printed plan reads in
    # deterministic order.
    def gather[I, R](self, items: Sequence[I], work: Callable[[I], R]) -> list[R | FailedError]:
        def _call(item: I) -> R | FailedError:
            try:
                return work(item)
            except FailedError as exc:
                return exc

        if len(items) <= 1 or self.dry_run:
            return [_call(item) for item in items]
        with ThreadPoolExecutor(max_workers=min(len(items), _MAX_PARALLEL)) as pool:
            futures = [pool.submit(_call, item) for item in items]
            return [future.result() for future in futures]

    def timed(self, step: str) -> _Timed:
        return _Timed(self, step)

    def defer(self, failure: HostFailure) -> None:
        if failure.alias in self.deferred:
            return
        self.deferred[failure.alias] = failure
        self.say(f"DEFERRED: {failure.alias} left out at {failure.step!r}: {failure.reason}")

    def live(self, runners: Sequence[str]) -> tuple[str, ...]:
        return tuple(alias for alias in runners if alias not in self.deferred)

    def gather_hosts[R](
        self,
        hosts: Sequence[str],
        *,
        gateway: str,
        step: str,
        work: Callable[[str], R],
        require_all: bool = True,
    ) -> dict[str, R]:
        answers: dict[str, R] = {}
        refusals: list[str] = []
        gateway_error: FailedError | None = None
        for alias, outcome in zip(hosts, self.gather(hosts, work), strict=True):
            if not isinstance(outcome, FailedError):
                answers[alias] = outcome
            elif require_all:
                refusals.append(str(outcome))
            elif alias == gateway:
                gateway_error = outcome
            else:
                self.defer(HostFailure(alias, step, str(outcome)))
        if refusals:
            raise RefusedError(f"refused before stop: {step}: " + "; ".join(refusals))
        if gateway_error is not None:
            raise gateway_error
        return answers

    def run_all[I, R](self, items: Sequence[I], work: Callable[[I], R]) -> list[R]:
        results: list[R] = []
        for outcome in self.gather(items, work):
            if isinstance(outcome, FailedError):
                raise outcome
            results.append(outcome)
        return results

    # meiva:note
    # Run one command on a host, saying it first. A read (`effect=False`) always runs; an effect
    # is only said under --dry-run. The command goes through the host's login shell once its
    # operating system is known, so the host's profile puts its own tools on PATH.
    def run(self, alias: str, script: str, *, effect: bool = True, stdin: str | None = None) -> str:
        # meiva:note
        # Only the commands that change a host carry the operation identity: a read is a
        # question, not an operation, and prefixing every probe would rewrite the exact text
        # several call sites match on. The effect commands are the ones the host's own `meiva`
        # answers, and that is where the audit row is written (task #6024).
        if effect:
            script = f"{shell_exports(self.operation)}\n{script}"
        self.say(f"[{alias}] {'$' if effect else 'read:'} " + script.replace("\n", "\n    "))
        if effect and self.dry_run:
            return ""
        process = self._ssh(alias, script, stdin=PIPE if stdin is not None else subprocess.DEVNULL)
        if stdin is not None and process.stdin is not None:
            process.stdin.write(stdin)
            process.stdin.close()
        lines: list[str] = []
        if process.stdout is not None:
            for raw in _text_lines(process.stdout):
                line = raw.rstrip("\n")
                lines.append(line)
                self.say(f"    {alias}| {line}")
        if rc := process.wait():
            raise FailedError(f"{alias}: exit {rc}: {lines[-1] if lines else 'no output'}")
        return "\n".join(lines)

    def _ssh(self, alias: str, script: str, *, stdin: int) -> subprocess.Popen[str]:
        if alias in self.os:
            script = login_shell(self.os[alias], script)
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30", alias, script]
        try:
            return subprocess.Popen(
                argv, stdin=stdin, stdout=PIPE, stderr=STDOUT, text=True, env=dict(self.env)
            )
        except OSError as exc:
            raise FailedError(f"{alias}: cannot run ssh: {exc}") from exc

    def _await_ready(self, stream: IO[str], alias: str, expected: str) -> None:
        last = "no output"
        for raw in stream:
            last = raw.rstrip("\n")
            self.say(f"    {alias}| {last}")
            if last == expected:
                return
        raise RefusedError(f"{alias}: stop admission refused: {redact(last)}")

    @contextmanager
    def hold(
        self, alias: str, script: str, *, ready: str, timeout: float
    ) -> Generator[Callable[[], None]]:
        self.say(f"[{alias}] hold: " + script.replace("\n", "\n    "))
        with self._ssh(alias, script, stdin=PIPE) as process, ThreadPoolExecutor(1) as worker:
            if process.stdin is None or process.stdout is None:
                process.kill()
                raise RefusedError(f"{alias}: stop admission pipes are unavailable")
            stdin, stdout = process.stdin, process.stdout

            def acknowledge() -> None:
                handshake = worker.submit(self._await_ready, stdout, alias, ready)
                try:
                    handshake.result(timeout=timeout)
                except TimeoutError as exc:
                    raise RefusedError(f"{alias}: stop admission timed out") from exc

            def require_live() -> None:
                try:
                    _ = stdin.write("check\n")
                    stdin.flush()
                except OSError as exc:
                    raise RefusedError(f"{alias}: stop admission connection closed") from exc
                acknowledge()

            try:
                acknowledge()
                yield require_live
            finally:
                with suppress(BrokenPipeError):
                    stdin.close()
                try:
                    _ = process.wait(timeout=_HELD_SSH_CLOSE_S)
                except subprocess.TimeoutExpired:
                    process.kill()
