"""Run the real Agent Host and record every database it opens on its event loop.

`watched_host` is the command that starts it. Each such open adds its call stack to `LOOP_OPENS` in
the Host's home, and `assert_opened_off_the_loop` reports them. While `SLOW_OPENS` exists there, every
open takes the seconds written in it, as on a machine whose disk is busy. While `COUNT_ENTRIES` exists
there, an open replaces it with `ENTRIES`, the Agent of each registry entry the process has in memory. While `HOLD_PLACE` exists
there, the Host stops for good just before it renames something to the path written in it, and then
creates `HELD_PLACE`: a test kills it at that point.
"""

import asyncio
import gc
import json
import os
import sys
import time
import traceback
from pathlib import Path

from base.host.atomic_io import write_text_atomic
from base.host.boundary.untyped import object_sequence
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.deploy_tools.composition.host_runtime import main

LOOP_OPENS = "opened-on-the-loop.txt"
SLOW_OPENS = "seconds-per-open"
COUNT_ENTRIES = "count-entries"
ENTRIES = "entries-in-memory.json"
HOLD_PLACE = "hold-rename-to"
HELD_PLACE = "rename-held"


def watched_host(home: Path) -> tuple[str, ...]:
    """The command that starts the real Host of `home`, without its other arguments."""
    module = "meiva_meta_harness.deploy_tools.composition.tests.watched_host"
    return (sys.executable, "-m", module, "--home", str(home))


def assert_opened_off_the_loop(home: Path) -> None:
    opened = home / LOOP_OPENS
    if opened.is_file():
        raise AssertionError(f"The Host opened a database on its event loop:\n{opened.read_text()}")


def _on_the_loop() -> bool:
    try:
        _ = asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _watch(report: Path, slow: Path) -> None:
    def opened(event: str, _args: tuple[object, ...]) -> None:
        if event != "sqlite3.connect":
            return
        if _on_the_loop():
            with report.open("a", encoding="utf-8") as out:
                _ = out.write("".join(traceback.format_stack(limit=14)) + "\n")
        try:
            seconds = float(slow.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        time.sleep(seconds)

    sys.addaudithook(opened)


def _count_entries(wanted: Path, found: Path) -> None:
    def opened(event: str, _args: tuple[object, ...]) -> None:
        if event != "sqlite3.connect" or not wanted.exists():
            return
        wanted.unlink(missing_ok=True)
        entries = [
            str(each.agent)
            for each in object_sequence(gc.get_objects())
            if isinstance(each, AgentConfig)
        ]
        write_text_atomic(found, json.dumps(entries), encoding="utf-8")

    sys.addaudithook(opened)


def _hold(hold: Path, held: Path) -> None:
    def renamed(event: str, args: tuple[object, ...]) -> None:
        if event != "os.rename" or _on_the_loop():
            return
        try:
            wanted = hold.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        if os.fsdecode(args[1]) == wanted:  # pyright: ignore[reportArgumentType]
            held.touch()
            while True:
                time.sleep(1)

    sys.addaudithook(renamed)


if __name__ == "__main__":
    _home = Path(sys.argv[sys.argv.index("--home") + 1])
    _watch(_home / LOOP_OPENS, _home / SLOW_OPENS)
    _count_entries(_home / COUNT_ENTRIES, _home / ENTRIES)
    _hold(_home / HOLD_PLACE, _home / HELD_PLACE)
    main()
