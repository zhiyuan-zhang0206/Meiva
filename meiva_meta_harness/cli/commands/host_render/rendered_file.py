from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal

from pydantic import TypeAdapter

from base.host.atomic_io import write_text_atomic
from base.telemetry import emit

LocalEditPolicy = Literal["preserve", "overwrite"]
_HASHES: TypeAdapter[dict[str, str]] = TypeAdapter(dict[str, str])


# meiva:note
# The sidecar records the sha256 of what converge last wrote; a destination whose
# hash differs from it changed outside converge. `on_local_edit` names the owner:
# `preserve` keeps a surface a person may own and leaves the record untouched,
# `overwrite` restores a repository-owned surface and moves the record with it.
# A destination with no record is adopted under either policy, and either hit
# logs one warning event (`converge_file_preserved` / `converge_file_overwritten`).
#
# The content is published atomically and owner-only from creation (the temporary file is created
# 0600 and the rename publishes only the fully written file), so a reader that watches the file
# never sees a torn render and a config carrying a bearer is never exposed
# through the process umask.
# meiva:link meiva_meta_harness/cli/commands/host_render/docs/rendered-files.md
def write_rendered_guarded(
    path: Path,
    content: str,
    hashes_path: Path,
    key: str,
    *,
    surface: str,
    on_local_edit: LocalEditPolicy = "preserve",
) -> str | None:
    recorded: dict[str, str] = {}
    if hashes_path.exists():
        recorded = _HASHES.validate_json(hashes_path.read_text(encoding="utf-8"))
    drift: str | None = None
    if path.exists() and key in recorded:
        current = hashlib.sha256(path.read_bytes()).hexdigest()
        if current != recorded[key]:
            if on_local_edit == "preserve":
                _report_local_edit("converge_file_preserved", path=path, key=key, surface=surface)
                return (
                    f"{path} was modified locally; not overwritten "
                    f"(remove it and re-run converge to restore from the rendered output)"
                )
            _report_local_edit("converge_file_overwritten", path=path, key=key, surface=surface)
            drift = (
                f"{path} was modified locally; overwritten from the rendered source "
                "(this surface is repository-owned)"
            )
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, content, encoding="utf-8", suffix="")
    recorded[key] = hashlib.sha256(content.encode("utf-8")).hexdigest()
    hashes_path.write_text(json.dumps(recorded, indent=2) + "\n", encoding="utf-8")
    return drift


def _report_local_edit(event_name: str, *, path: Path, key: str, surface: str) -> None:
    emit(
        "telemetry",
        event_name,
        level="warning",
        source="converge",
        attributes={"path": str(path), "key": key, "surface": surface},
    )
