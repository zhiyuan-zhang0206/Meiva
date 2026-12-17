# meiva:note
# `meiva skill` — update the built-in skills in the load dir and scan skill directories.
#
# Builders plus their `_h_*` handlers. Handlers lazy-import their `cmd_*` implementation from
# ``cli.commands`` so parser building never loads Settings (see ``cli.main`` module docstring).

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from base.host.boundary.options import options


@dataclass(frozen=True)
class _SkillUpdateOptions:
    names: Sequence[str]


@dataclass(frozen=True)
class _SkillScanOptions:
    target: str


def _h_skill_update(args: argparse.Namespace) -> int:
    from cli.commands.extensions.skill import cmd_skill_update
    from cli.commands.extensions.skills_sync import source_binding
    from cli.database.runtime import runtime_of

    runtime = runtime_of(args)
    return cmd_skill_update(
        list(options(args, _SkillUpdateOptions).names),
        repo=runtime.checkout,
        binding=source_binding(runtime.session.user_home, runtime.config.process_environment()),
        home=runtime.home,
    )


def _h_skill_scan(args: argparse.Namespace) -> int:
    from base.paths.expand import expand_home
    from cli.commands.extensions.skill import cmd_skill_scan
    from cli.database.runtime import runtime_of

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
        help="update the built-in skills in the load dir ($MEIVA_HOME/skills/) and scan skill directories",
    )
    skill_sub = skill_p.add_subparsers(dest="skill_cmd", required=True)

    # `meiva skill update [name ...]` — converge only lands missing copies; replacing an existing
    # copy is this command. A differing local copy is replaced (and reported).
    skill_update_p = skill_sub.add_parser(
        "update",
        help="update the built-in skills from this checkout (replaces differing local copies)",
    )
    skill_update_p.add_argument(
        "names", nargs="*", help="skill names to update (default: all built-in skills)"
    )
    skill_update_p.set_defaults(func=_h_skill_update)

    # meiva:note
    # `meiva skill scan` — read what the supply-chain scanner sees in a skill directory.
    skill_scan_p = skill_sub.add_parser(
        "scan",
        help="run the supply-chain scan over a skill in the load dir or any directory",
    )
    skill_scan_p.add_argument("target", help="skill directory name under the load dir, or a path")
    skill_scan_p.set_defaults(func=_h_skill_scan)
