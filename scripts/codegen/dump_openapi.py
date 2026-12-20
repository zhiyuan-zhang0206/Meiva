"""Write the frontend OpenAPI components document used by TypeScript codegen."""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from meiva_meta_harness.host.env.boot_actions import enter_scratch_home

if __name__ == "__main__":
    _ = enter_scratch_home()

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from scripts.codegen.openapi_schema import openapi_schema


def _product_version() -> str:
    pyproject = Path(__file__).resolve().parent.parent.parent / "pyproject.toml"
    document = object_of(tomllib.loads, pyproject.read_text(encoding="utf-8"))
    project = document["project"] if is_object_dict(document) else None
    version = project["version"] if is_object_dict(project) else None
    if not isinstance(version, str):
        raise TypeError(f"{pyproject} [project].version is not a string")
    return version


def main() -> int:
    spec = openapi_schema(_product_version())
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "ui/web/openapi.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    # Trailing newline so the pre-commit `end-of-file-fixer` hook stops
    # touching this generated file (POSIX text file convention + reduces
    # noise of "false drift" from the codegen-fresh hook).
    _ = out.write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"OpenAPI spec -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
