# meiva:note
# The process profiles a launcher can select, and the one door from a delivered string to them.
#
# `MEIVA_PROCESS_PROFILE` is set by the process launcher, never by hand. Every branch that
# decides on it (which config domains a process builds, which credential it presents, which
# projections the env authority keeps) takes a `ProcessProfile`, so a misspelt marker is refused
# where the string enters (`parse_process_profile`) instead of passing for "some other profile"
# in a comparison. The config layer maps each profile to its domains
# (the former per-process config profiles).
from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

MEIVA_PROCESS_PROFILE_ENV = "MEIVA_PROCESS_PROFILE"
LAUNCHER_PROFILE_ENV_KEY = "MEIVA_LAUNCHER_PROFILE"
ProcessProfile = Literal["gateway", "agent", "runner"]
PROCESS_PROFILE_NAMES: tuple[ProcessProfile, ...] = ("gateway", "agent", "runner")


def parse_process_profile(value: str) -> ProcessProfile:
    for profile in PROCESS_PROFILE_NAMES:
        if profile == value:
            return profile
    raise profile_unknown_error(value)


def profile_unknown_error(profile: str) -> ValueError:
    return ValueError(
        f"{MEIVA_PROCESS_PROFILE_ENV}={profile!r} is not a known process profile; "
        f"must be one of {sorted(PROCESS_PROFILE_NAMES)} — the marker is set by the "
        f"process launcher, not by hand"
    )


# meiva:note
# The launcher's process profile for this process tree, live or recorded.
#
# A launcher-spawned daemon or agent carries the live `MEIVA_PROCESS_PROFILE`
# marker. A CLI entry point pops that marker before dispatch after recording the value as
# `LAUNCHER_PROFILE_ENV_KEY`, so a boot pass reached through a CLI still knows the launcher
# context (#4334). None when the tree has no launcher context at all — a plain shell or test
# process. A value that is not a `ProcessProfile` raises (`parse_process_profile`): the marker is
# set by the launcher, and a misspelling must not pass for "some other profile".
def launcher_context(env: Mapping[str, str]) -> ProcessProfile | None:
    value = env.get(MEIVA_PROCESS_PROFILE_ENV) or env.get(LAUNCHER_PROFILE_ENV_KEY)
    return parse_process_profile(value) if value else None
