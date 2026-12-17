"""Unit tests for the bootstrap config allowlist (Plan B2)."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from base import config
from base.config.service_read import ConfigAuthority
from base.packages.plugin_providers import build_model_catalog
from base.packages.plugins.config_registration import plugin_bootstrap_config
from base.paths import meiva_home


@pytest.fixture
def bootstrap_authority(tmp_path: Path) -> ConfigAuthority:
    """Name the tested gateway snapshot without switching its home."""
    from base import config

    complete = config.Settings(profile=None)
    return ConfigAuthority(complete, complete, tmp_path / ".env")


@pytest.fixture
def serve_generation(seed_write_generation: Callable[[Path], Any]) -> Callable[[Path], None]:
    """Make `home` a local gateway home keeping an active generation (never served)."""

    def serve(home: Path) -> None:
        (home / ".env").touch()
        seed_write_generation(home)

    return serve


@pytest.mark.usefixtures("served_gateway_home")
def test_bootstrap_values_use_env_aliases_and_skip_unset(
    bootstrap_authority: ConfigAuthority,
) -> None:
    vals = config.bootstrap_config_values(
        bootstrap_authority,
        provider_key_envs=(
            binding.key_env for binding in build_model_catalog(home=meiva_home()).bindings.values()
        ),
        plugin_cluster_config=plugin_bootstrap_config(home=meiva_home()),
    )
    # values are strings
    assert all(isinstance(v, str) for v in vals.values())


@pytest.mark.usefixtures("served_gateway_home")
def test_bootstrap_excludes_machine_local_fields(bootstrap_authority: ConfigAuthority) -> None:
    # Machine-local / bootstrap / per-host fields must never be relayed.
    vals = config.bootstrap_config_values(
        bootstrap_authority,
        provider_key_envs=(
            binding.key_env for binding in build_model_catalog(home=meiva_home()).bindings.values()
        ),
        plugin_cluster_config=plugin_bootstrap_config(home=meiva_home()),
    )
    for excluded in (
        "MEIVA_MACHINE_NAME",
        "MEIVA_GATEWAY_URL",
        "MEIVA_GATEWAY_PIDFILE",
    ):
        assert excluded not in vals


def test_bootstrap_serves_explicit_set_to_empty(
    tmp_path: Path,
    serve_generation: Callable[[Path], None],
    bootstrap_authority: ConfigAuthority,
) -> None:
    """A field explicitly set to empty on the gateway (e.g.
    MEIVA_SKILLS_TO_INJECT_INTO_SYSTEM_PROMPT="" exported by the bench
    entrypoint) is served as ALIAS="" rather than dropped. Dropping it would
    silently revert the recipient to the field default — a bench agent then
    got the default skill index back and crashed on the disabled meiva.skills
    (issue #948)."""
    serve_generation(tmp_path)
    runtime: Any = bootstrap_authority.runtime
    runtime.agent.skills_to_inject_into_system_prompt = []

    vals = config.bootstrap_config_values(
        bootstrap_authority,
        provider_key_envs=(
            binding.key_env for binding in build_model_catalog(home=meiva_home()).bindings.values()
        ),
        plugin_cluster_config=plugin_bootstrap_config(home=meiva_home()),
    )
    assert vals["MEIVA_SKILLS_TO_INJECT_INTO_SYSTEM_PROMPT"] == ""


def test_bootstrap_still_skips_none(
    tmp_path: Path,
    serve_generation: Callable[[Path], None],
    bootstrap_authority: ConfigAuthority,
) -> None:
    """None (no value at all) stays unserved — env text can't express it; the
    recipient falls back to the field default. Distinct from set-to-empty."""
    serve_generation(tmp_path)
    runtime: Any = bootstrap_authority.runtime
    runtime.observability.trace_strip_content = None

    vals = config.bootstrap_config_values(
        bootstrap_authority,
        provider_key_envs=(
            binding.key_env for binding in build_model_catalog(home=meiva_home()).bindings.values()
        ),
        plugin_cluster_config=plugin_bootstrap_config(home=meiva_home()),
    )
    assert "MEIVA_TRACE_STRIP_CONTENT" not in vals


def test_bootstrap_fields_are_valid_field_names() -> None:
    # every allowlisted field name must exist on Settings
    for name in config.BOOTSTRAP_FIELDS:
        assert name in config.FIELD_INFOS, name


@pytest.mark.usefixtures("served_gateway_home")
def test_bootstrap_includes_all_required_fields(bootstrap_authority: ConfigAuthority) -> None:
    # A gateway-sourced agent-runner builds Settings from ONLY this bundle (+ the
    # tiny bootstrap env). Every required no-default field's alias must be in the
    # bundle, else Settings() raises ValidationError and the daemon cannot boot.
    from pydantic_core import PydanticUndefined

    def alias_of(name: str) -> str:
        f = config.FIELD_INFOS[name]
        return f.serialization_alias or f.alias or name.upper()

    required_aliases = {
        alias_of(name)
        for name, f in config.FIELD_INFOS.items()
        if f.default is PydanticUndefined and f.default_factory is None
    }
    bundle = set(
        config.bootstrap_config_values(
            bootstrap_authority,
            provider_key_envs=(
                binding.key_env
                for binding in build_model_catalog(home=meiva_home()).bindings.values()
            ),
            plugin_cluster_config=plugin_bootstrap_config(home=meiva_home()),
        )
    )
    missing = required_aliases - bundle
    assert not missing, f"bundle omits required Settings fields: {sorted(missing)}"


@pytest.mark.usefixtures("served_gateway_home")
def test_bootstrap_serves_no_daemon_health_port(bootstrap_authority: ConfigAuthority) -> None:
    """No `MEIVA_*_HEALTH_PORT` travels from the gateway to a runner.

    A port block is a property of the CLUSTER while the collision domain is one
    MACHINE's localhost namespace; serving these made two agent-runners of the
    same cluster on one machine take the same ports by construction (issue #977).
    Nothing here is cluster-constrained — a runner computes its own ops URL from
    its own `ops` endpoint row and registers it, and the gateway reads that URL
    back off the machines row.

    Asserted against the live service->env-var map, and on BOTH the served
    payload and the field allowlist: `bootstrap_config_values` skips a None, so a
    field that regained cluster scope would pass a payload-only check on any
    gateway that had not set it."""
    from base.host.env.registry import health_port_env_aliases

    health_aliases = set(health_port_env_aliases().values())
    assert not (
        health_aliases
        & set(
            config.bootstrap_config_values(
                bootstrap_authority,
                provider_key_envs=(
                    binding.key_env
                    for binding in build_model_catalog(home=meiva_home()).bindings.values()
                ),
                plugin_cluster_config=plugin_bootstrap_config(home=meiva_home()),
            )
        )
    )
    assert not (health_aliases & {config.field_alias(n) for n in config.BOOTSTRAP_FIELDS})


# ── data-plane URLs are served with the gateway's reachable host, not loopback ──
#
# A remote agent-runner materializes the payload and dials the URLs it got; a
# loopback host would make it dial ITSELF. The gateway's own .env keeps
# 127.0.0.1 (it dials itself over loopback), so the swap happens at serve time
# when the gateway has a non-loopback reachable host (MEIVA_MACHINE_HOST).
