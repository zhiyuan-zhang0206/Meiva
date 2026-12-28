"""Ask the operating system which Claude Code background commands are still running."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

import psutil


def held_task_outputs(pids: Iterable[int]) -> frozenset[str]:
    """Task ids whose `tasks/<id>.output` file a process under one of `pids` holds open.

    Claude Code runs a shell command as a child of the session process with its output in that file,
    so a background command runs exactly as long as some process holds it. The record cannot say
    this: Claude Code writes no completion notice for some commands.
    """
    held: set[str] = set()
    for pid in pids:
        try:
            children = psutil.Process(pid).children(recursive=True)
        except psutil.NoSuchProcess:
            continue
        for child in children:
            try:
                opened = child.open_files()
            except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied):
                continue
            for file in opened:
                path = Path(file.path)
                if path.parent.name == "tasks" and path.suffix == ".output":
                    held.add(path.stem)
    return frozenset(held)
