from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path

from base.lm.harness.handoff import (
    DEFAULT_DISCIPLINE,
    DEFAULT_ENTRIES,
    DEFAULT_OVERLAPS,
    ClusterFact,
    EntryPoint,
    Handoff,
)

# meiva:note
# Two properties of `agy`'s tool runtime cannot be fixed by the adapter, only
# disclosed to the agent: every `run_command` is a fresh shell, and the process
# group is killed when the turn ends. Leaving them implicit produces work that
# "succeeds" while the second command runs in the wrong directory, or a resident
# bootstrap that dies with the turn. The text lives here, next to the code that
# cannot change the behaviour.
# meiva:link base/lm/harness/antigravity/docs/antigravity.md
SHELL_SEMANTICS: tuple[str, ...] = (
    "Every `run_command` call starts a fresh shell: `cd` and `export` do not carry over "
    "to the next call. Put the working directory and every variable in the same command "
    "line, or use absolute paths.",
    "`run_command` runs non-interactively with stdin closed (`/dev/null`) under modern GNU "
    "bash. Commands that read stdin (like `cat` or `wc` without an input file or pipe) receive "
    "an immediate EOF rather than hanging.",
    "A background process started with `&` is killed when your turn ends. For work that "
    "should outlive the turn, prefer `meiva.shell.run_background` (visible in the "
    "Inspector, survives restarts, and notifies you on exit) or `meiva.schedules` for "
    "timed or periodic checks.",
    "A fresh `\"$MEIVA_PYTHON\" -c 'import meiva; ...'` command attaches your agent identity "
    "and loads the SDK plugin surface on first use (~5-15s on cold start): pass "
    "`WaitMsBeforeAsync=10000` on synchronous `meiva.*` commands and batch related SDK "
    'calls into one `"$MEIVA_PYTHON" -c` invocation so short waits do not background them '
    "mid-call.",
)


# meiva:note
# A `Handoff` that also carries the `agy` shell semantics.
def build_handoff(
    *,
    agent_id: int,
    instruction: str,
    machine: str,
    workspace: Path,
    home: Path,
    label: str | None = None,
    cluster: Iterable[ClusterFact] = (),
    entries: Iterable[EntryPoint] = DEFAULT_ENTRIES,
    overlaps: Sequence[str] = DEFAULT_OVERLAPS,
    discipline: Sequence[str] = DEFAULT_DISCIPLINE,
) -> Handoff:
    return Handoff(
        agent_id=agent_id,
        instruction=instruction,
        machine=machine,
        workspace=workspace,
        home=home,
        label=label,
        cluster=tuple(cluster),
        entries=tuple(entries),
        overlaps=(*overlaps, *SHELL_SEMANTICS),
        discipline=tuple(discipline),
    )
