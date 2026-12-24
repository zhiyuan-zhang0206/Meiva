# meiva:note
# `meiva skill` — scan skill directories.
#
# Builders plus their `_h_*` handlers. Handlers lazy-import their `cmd_*` implementation from
# ``meiva_meta_harness.cli.commands`` so parser building never loads Settings (see ``meiva_meta_harness.cli.main`` module docstring).

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass

from base.host.boundary.options import options


@dataclass(frozen=True)
class _SkillScanOptions:
    target: str


def _h_skill_scan(args: argparse.Namespace) -> int:
    from base.paths.expand import expand_home
    from meiva_meta_harness.cli.commands.extensions.skill import cmd_skill_scan
    from meiva_meta_harness.cli.database.runtime import runtime_of

    runtime = runtime_of(args)
    # meiva:note
    # `~` is the home this invocation read; `~someone/...` is refused rather than resolved
    # through the password database.
    try:
        target = str(
            expand_home(
                options(args, _SkillScanOptions).target, user_home=runtime.session.user_home
            )
        )
    except ValueError as exc:
        print(f"[meiva skill scan] {exc}", file=sys.stderr)
        return 1

    return cmd_skill_scan(target, home=runtime.home)


def add_skill_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    skill_p = sub.add_parser(
        "skill",
        help="scan skill directories (add your own skills to $MEIVA_HOME/skills/)",
    )
    skill_sub = skill_p.add_subparsers(dest="skill_cmd", required=True)

    # meiva:note
    # `meiva skill scan` — read what the supply-chain scanner sees in a skill directory.
    skill_scan_p = skill_sub.add_parser(
        "scan",
        help="run the supply-chain scan over a skill in the load dir or any directory",
    )
    skill_scan_p.add_argument("target", help="skill directory name under the load dir, or a path")
    skill_scan_p.set_defaults(func=_h_skill_scan)
