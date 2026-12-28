# meiva:note
# `meiva skill` subcommands over skill directories.
#
# `$MEIVA_HOME/skills/` holds the built-in skills the Host copies there and the user's own; every
# top-level directory there loads.

from __future__ import annotations

import sys
from pathlib import Path


# meiva:note
# `meiva skill scan <name-or-path>` — print the supply-chain scan report for a skill directory
# under the load dir or anywhere on disk.
#
#     Exit code 2 on critical findings, so a caller can gate on it; 0 when only notices remain.
def cmd_skill_scan(target: str, *, home: Path) -> int:
    from base import paths
    from meiva.support.packages.skills import scan, scan_package

    root = Path(target)
    if not root.is_dir():
        root = paths.skills_dir(home) / target
    if not root.is_dir():
        print(
            f"[meiva skill scan] no directory at '{target}' nor {paths.skills_dir(home) / target}.",
            file=sys.stderr,
        )
        return 1
    findings = scan_package(root)
    print(f"[meiva skill scan] {root}")
    print(scan.render(findings, package=root.name))
    return 2 if scan.criticals(findings) else 0
