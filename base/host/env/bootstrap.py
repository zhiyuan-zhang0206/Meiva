"""Launch facts read before Settings exists.

Every unit's configuration is its own environment and `$MEIVA_HOME/.env`; there
is no remote configuration fetch. The environment and home are supplied by the
caller.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeGuard

from base.host.boundary.untyped import object_of
from base.host.env.boot_policy import serve_flag
from base.host.env.process_profile import (
    MEIVA_PROCESS_PROFILE_ENV,
    ProcessProfile,
    parse_process_profile,
)


def _is_object_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


LAUNCHER_PROFILE_ENV_KEY = "MEIVA_LAUNCHER_PROFILE"


_GENERATION_ENV = "MEIVA_DB_GENERATION"
# meiva:note
# Environment key name for the unit API token, not a literal credential.
_API_TOKEN_ENV = "MEIVA_API_TOKEN"  # noqa: S105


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
# What a process's launch environment says about the credential it presents to the gateway.
#
# Read once by the process's config boot (`ConfigBoot.launch_facts`) and handed to the
# consumers that decide on it (`GatewayAccess`): `machine_token` is the machine API token the
# launcher (or the boot pass, for an admitted operator) delivered; `launcher_profile` the
# launcher tree's profile, live or recorded; `gateway_home` whether this unit serves the
# gateway, so its config source is its own `.env`.
@dataclass(frozen=True)
class LaunchFacts:
    machine_token: str | None = field(repr=False)
    launcher_profile: ProcessProfile | None
    gateway_home: bool


# meiva:note
# The `LaunchFacts` of the environment `env` and the home's `.env` values `env_file`.
def launch_facts(env: Mapping[str, str], *, env_file: Mapping[str, str]) -> LaunchFacts:
    from base.host.net.auth import delivered_token

    return LaunchFacts(
        machine_token=delivered_token(env),
        launcher_profile=launcher_context(env),
        gateway_home=config_source_is_local(env, env_file=env_file),
    )


# meiva:note
# Whether `env` carries exactly this runner home's installed unit
# login (`base.host.db_authority.unit`) with its generation marker.
#
# `home` is the resolved home the boot entry read (base/config/_lite.py); this
# canonicalizes it, never expands a tilde against the process's user database.
def is_delivered_unit_login(env: Mapping[str, str], *, home: Path) -> bool:
    generation = env.get(_GENERATION_ENV)
    home = home.resolve()
    if not generation or not (home / "db-authority" / "unit.json").exists():
        return False
    from base.host.db_authority.unit import is_delivered_login

    return is_delivered_login(home, env.get("MEIVA_DB_URL"), generation)


# meiva:note
# Deliver the runner's login and API token before its bootstrap fetch.
#
# A launcher delivery of this home's installed capability is kept. An
# admitted operator consumes the installed capability. A refused process
# keeps the credential-free endpoint and returns its first-dial reason.
def deliver_unit_authority(env: MutableMapping[str, str], *, home: Path) -> EnvBootResult:
    if is_delivered_unit_login(env, home=home):
        return EnvBootResult()
    home = home.resolve()
    context = launcher_context(env)
    if context is not None:
        # meiva:note
        # The refusal names the way out, because the marker is written by the platform's
        # session bootstrap and cannot be removed by the process that carries it (2026-10-28:
        # a seat respawner spent a night on this, then found unit_delivery/unit_api_delivery).
        return EnvBootResult(
            db_authority_refusal=(
                f"this {context}-profile agent-runner process was launched without its unit's "
                "database login; only the root launcher delivers it. Where this process is "
                f"launched, deliver MEIVA_DB_URL, {_GENERATION_ENV} and {_API_TOKEN_ENV} from "
                "this home's db-authority/unit.json "
                "(base.host.db_authority.unit.unit_delivery / unit_api_delivery); while a "
                "profile marker is set the boot path does not consume the installed login itself"
            )
        )
    from base.host.db_authority.model import AuthorityRefusedError
    from base.host.db_authority.unit import consume_unit

    try:
        capability = consume_unit(home)
    except (AuthorityRefusedError, ValueError, OSError) as exc:
        return EnvBootResult(
            db_authority_refusal=f"no database authority for this agent-runner process: {exc}"
        )
    env["MEIVA_DB_URL"] = capability.dsn
    env[_GENERATION_ENV] = str(capability.generation.number)
    env[_API_TOKEN_ENV] = capability.api.token
    return EnvBootResult()


def service_plugin_config_packet(env: Mapping[str, str]) -> str | None:
    """The launcher's fixed plugin config snapshot for this service generation.

    Separate from cluster bootstrap: a later bootstrap fetch must not replace
    the values captured by this unit's manifest and gate.
    """
    from base.host.env.registry import SERVICE_PLUGIN_CONFIG_ENV

    return env.get(SERVICE_PLUGIN_CONFIG_ENV)


def cluster_plugin_config_values(env: Mapping[str, str], plugin: str) -> dict[str, object] | None:
    """One plugin's cluster projection from the existing bootstrap payload.

    This carrier never contains host fields or service birth snapshots. Schema
    admission belongs to the declared plugin class at its composition boundary.
    """
    from base.host.env.registry import PLUGIN_CLUSTER_CONFIG_ENV

    packet = env.get(PLUGIN_CLUSTER_CONFIG_ENV)
    if packet is None:
        return None
    raw = object_of(json.loads, packet)
    if not _is_object_dict(raw):
        raise TypeError("plugin cluster config must be a JSON object")
    if plugin not in raw:
        return None
    values = raw[plugin]
    if not _is_object_dict(values):
        raise TypeError(f"plugin cluster config {plugin!r} must be a JSON object")
    return values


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
