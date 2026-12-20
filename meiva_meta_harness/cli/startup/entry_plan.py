# meiva:note
# Pure entry-point plans for the `meiva` CLI: launcher profile recording.

from __future__ import annotations

from collections.abc import MutableMapping

__all__ = [
    "LAUNCHER_PROFILE_ENV_KEY",
    "PROCESS_PROFILE_ENV_KEY",
    "normalize_profile_env",
]

PROCESS_PROFILE_ENV_KEY = "MEIVA_PROCESS_PROFILE"
LAUNCHER_PROFILE_ENV_KEY = "MEIVA_LAUNCHER_PROFILE"


# meiva:note
# Pop the launcher's process profile from `environ`, recording it under
# `MEIVA_LAUNCHER_PROFILE` for the boot pass.
def normalize_profile_env(environ: MutableMapping[str, str]) -> None:
    launcher_profile = environ.pop(PROCESS_PROFILE_ENV_KEY, None)
    if launcher_profile:
        environ[LAUNCHER_PROFILE_ENV_KEY] = launcher_profile
