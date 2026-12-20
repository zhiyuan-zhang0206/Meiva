from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

from base.api_contracts.agent_contract import HarnessAdapterKind, harness_adapter_facts
from meiva_meta_harness.domain.birth.harness import HarnessProbe


def cmd_harness_status(rows: Sequence[HarnessProbe]) -> int:
    for row in rows:
        location = (
            "built in"
            if harness_adapter_facts(row.harness).kind is HarnessAdapterKind.BUILT_IN
            else row.binary or "-"
        )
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
# `meiva harness verify-sessions`: exit 1, naming each file, while a session record of this
# home is in a layout the code cannot read; old-layout records are converted by the one-time
# migration.
# meiva:link meiva_meta_harness/harness/docs/session-identity.md
def cmd_harness_verify_sessions(*, home: Path) -> int:
    from base import paths
    from meiva_meta_harness.harness.registry import unreadable_records

    problems = unreadable_records(paths.harness_sessions_dir(home=home))
    for line in problems:
        print(f"harness session record: {line}", file=sys.stderr)
    if problems:
        print("old-layout records are converted by the one-time migration", file=sys.stderr)
        return 1
    return 0
