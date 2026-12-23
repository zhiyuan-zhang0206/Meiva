"""Run the real Agent Host and record every database it opens on its event loop.

`watched_host` is the command that starts it. Each such open adds its call stack to `LOOP_OPENS` in
the Host's home, and `assert_opened_off_the_loop` reports them. While `SLOW_OPENS` exists there, every
open takes the seconds written in it, as on a machine whose disk is busy.
"""

import asyncio
import sys
import time
import traceback
from pathlib import Path

from meiva_meta_harness.deploy_tools.composition.host_runtime import main

LOOP_OPENS = "opened-on-the-loop.txt"
SLOW_OPENS = "seconds-per-open"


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


if __name__ == "__main__":
    _home = Path(sys.argv[sys.argv.index("--home") + 1])
    _watch(_home / LOOP_OPENS, _home / SLOW_OPENS)
    main()
