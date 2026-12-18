"""Launch facts read before Settings exists.

Every unit's configuration is its own environment and `$MEIVA_HOME/.env`; there
is no remote configuration fetch. The environment and home are supplied by the
caller.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TypeGuard

from base.host.env.boot_policy import serve_flag
from base.host.env.process_profile import (
    MEIVA_PROCESS_PROFILE_ENV,
    ProcessProfile,
    parse_process_profile,
)


def _is_object_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


LAUNCHER_PROFILE_ENV_KEY = "MEIVA_LAUNCHER_PROFILE"


# meiva:note
# Authority facts from one environment delivery, retained by its boot owner.
#
# A refusal is reported only when that owner's credential-free DB URL is
# dialed. Later environment deliveries cannot change this result.
@dataclass(frozen=True, slots=True)
class EnvBootResult:
    db_authority_refusal: str | None = None


# meiva:note
# The launcher's process profile for this process tree, live or recorded.
#
# A launcher-spawned daemon or agent carries the live `MEIVA_PROCESS_PROFILE`
# marker. A CLI entry point pops that marker before dispatch (the CLI is
# settings-full by design) after recording the value as
# `LAUNCHER_PROFILE_ENV_KEY` (cli/main.py `_normalize_process_profile`), so a
# boot pass reached through a CLI still knows the launcher context (#4334).
# None when the tree has no launcher context at all — a plain shell or test
# process — and the projection exemptions stay off. A value that is not a `ProcessProfile`
# raises (`parse_process_profile`): the marker is set by the launcher, and a misspelling must
# not pass for "some other profile" in the credential and projection branches that compare it.
def launcher_context(env: Mapping[str, str]) -> ProcessProfile | None:
    value = env.get(MEIVA_PROCESS_PROFILE_ENV) or env.get(LAUNCHER_PROFILE_ENV_KEY)
    return parse_process_profile(value) if value else None


# meiva:note
# Whether this unit's config source is its own `$MEIVA_HOME/.env` with its data-plane values.
#
# A unit that serves the gateway flag must hold its required data-plane values in its own `.env`
# (the boot fails fast when they are missing). Every other process (an agent host, its children,
# CI, dev tools) constructs Settings from its local env/.env with never-dialed placeholders for
# those values. There is no remote configuration source: the gateway `/api/bootstrap` fetch and
# its mirror were retired with the PG cluster.
#
# The serve-gateway flag is read settings-free (`env` > `env_file` > False) because this runs
# DURING the Settings import. `env` is the process environment (`os.environ` at a composition
# root) and `env_file` the home's `.env` values (`dotenv_file.read_env_aliases`).
def config_source_is_local(env: Mapping[str, str], *, env_file: Mapping[str, str]) -> bool:
    return serve_flag("MEIVA_MACHINE_SERVE_GATEWAY", env, env_file)
