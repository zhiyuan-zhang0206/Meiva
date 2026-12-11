from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import TextIO

from base.agents.birth.harness import HarnessProbe
from base.api_contracts.agent_contract import Harness


def cmd_harness_status(rows: Sequence[HarnessProbe]) -> int:
    for row in rows:
        location = "built in" if row.harness is Harness.MEIVA else row.binary or "-"
        path_note = " (off PATH)" if row.binary and not row.on_path else ""
        print(f"{row.harness.value}  [{row.status}]  {location}{path_note}  {row.reason}")
        for model in row.models:
            efforts = ", ".join(model.reasoning_effort_options)
            default = (
                f" (default: {model.reasoning_effort_default})"
                if model.reasoning_effort_default
                else ""
            )
            print(f"  {model.id}{f'  {efforts}{default}' if efforts else ''}")
    return 0


# meiva:note
# A harness child reaches the cluster through an attachment, and the bridge wants one
# command it can run without writing a bootstrap file. `exec` therefore reads the
# script the same way `impersonate exec` does (a file, or stdin as `-`) and runs it
# inside the attachment, so the child's own `meiva.*` calls carry the borrowed
# identity. The opener is injected so the command is testable without a cluster.
# meiva:link meiva/self/harness/docs/harness-attach.md
AttachmentOpener = Callable[..., AbstractContextManager[object]]


def cmd_harness_exec(
    *,
    file: str | None,
    handle: str | None,
    agent_id: int | None,
    session_id: str | None,
    opener: AttachmentOpener | None = None,
    stdin: TextIO,
) -> int:
    from meiva.boot import HarnessAttachError

    try:
        return _exec(
            file=file,
            handle=handle,
            agent_id=agent_id,
            session_id=session_id,
            opener=opener,
            stdin=stdin,
        )
    except (HarnessAttachError, RuntimeError, ValueError, OSError) as exc:
        print(f"harness: {exc}", file=sys.stderr)
        return 1


def _exec(
    *,
    file: str | None,
    handle: str | None,
    agent_id: int | None,
    session_id: str | None,
    opener: AttachmentOpener | None,
    stdin: TextIO,
) -> int:
    import meiva

    if handle is None or not handle.strip():
        raise ValueError(
            "harness handle is required: run inside the bridge-launched shell with "
            "MEIVA_HARNESS_HANDLE, or supply --handle; --agent-id only checks identity"
        )
    code = stdin.read() if file is None or file == "-" else Path(file).read_text(encoding="utf-8")
    if not code.strip():
        raise ValueError("Python input must be nonempty")
    open_attachment = opener if opener is not None else _default_opener()
    with open_attachment(handle, agent_id=agent_id, session_id=session_id):
        exec(
            compile(code, file or "<meiva-harness>", "exec"),
            {"__name__": "__main__", "meiva": meiva},
        )
    return 0


def _default_opener() -> AttachmentOpener:
    from meiva.self.harness.attachment import open_attachment

    return open_attachment


# meiva:note
# `meiva harness verify-sessions`: exit 1, naming each file, while a session record of this
# home is in a layout the code cannot read. `meiva update up` runs it on every host after the
# start; the cure is `meiva converge`.
# meiva:link base/lm/harness/docs/session-identity.md
def cmd_harness_verify_sessions(*, home: Path) -> int:
    from base import paths
    from base.lm.harness.registry import unreadable_records

    problems = unreadable_records(paths.harness_sessions_dir(home=home))
    for line in problems:
        print(f"harness session record: {line}", file=sys.stderr)
    if problems:
        print("run `meiva converge` on this host to migrate them", file=sys.stderr)
        return 1
    return 0
