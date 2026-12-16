# meiva:note
# Pure entry-point plans for the `meiva` CLI: lite-config opt-in and launcher profile
# recording.

from __future__ import annotations

from collections.abc import MutableMapping, Sequence

__all__ = [
    "LAUNCHER_PROFILE_ENV_KEY",
    "LITE_VERBS",
    "PROCESS_PROFILE_ENV_KEY",
    "normalize_profile_env",
    "select_lite_api_token",
    "uses_lite_config",
]

PROCESS_PROFILE_ENV_KEY = "MEIVA_PROCESS_PROFILE"
LAUNCHER_PROFILE_ENV_KEY = "MEIVA_LAUNCHER_PROFILE"

# meiva:note
# Settings-lite verbs: they must construct Settings while the gateway is down, so `cli.main` opts
# them out of the gateway config fetch that every other process performs at Settings build. The
# fetch decision itself is role-derived (base.host.env.bootstrap.config_source_is_local).
LITE_VERBS = frozenset(
    {
        "pty",
        "agents",
        "schedules",
        "logs",
        "mcp",
        "memory",
        "plugins",
        "skill",
        "permissions",
    }
)


# meiva:note
# Pop the launcher's process profile from `environ`, recording it under
# `MEIVA_LAUNCHER_PROFILE` for the boot pass.
def normalize_profile_env(environ: MutableMapping[str, str]) -> None:
    launcher_profile = environ.pop(PROCESS_PROFILE_ENV_KEY, None)
    if launcher_profile:
        environ[LAUNCHER_PROFILE_ENV_KEY] = launcher_profile


# meiva:note
# Whether a CLI invocation with `args_in` opts out of the gateway config fetch.
def uses_lite_config(args_in: Sequence[str]) -> bool:
    if tuple(args_in[:2]) == ("harness", "status"):
        return True
    return bool(args_in) and args_in[0] in LITE_VERBS


# meiva:note
# Choose the API token a lite CLI verb should place into its environment, or None
# when the caller already holds a token, runs under a launcher context, reads
# local config, or has no installed runner capability.
def select_lite_api_token(
    *,
    explicit_bearer: str | None,
    has_launcher_context: bool,
    local_config_source: bool,
    capability_bearer: str | None,
) -> str | None:
    if explicit_bearer or has_launcher_context or local_config_source:
        return None
    return capability_bearer
