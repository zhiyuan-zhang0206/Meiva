from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
import pytest

from base import config
from base.clock import SYSTEM_TIMERS
from base.cluster.authority.tests.unit_capability_support import MACHINE, issue, open_issued
from base.config.service_read import ConfigAuthority, served_db_endpoint
from base.host.db_authority import delivery, model, unit
from base.host.system.tests.fake_commands import real_commands_host
from base.packages.plugin_providers import build_model_catalog
from base.packages.plugins.config_registration import plugin_bootstrap_config
from base.paths import meiva_home
from base.paths.tests.homes import point_home
from cli.commands.data_plane import completion
from cli.commands.data_plane import pgbouncer as pooler
from cli.commands.data_plane.tests.data_plane_records import data_plane_config as data_plane_config
from cli.commands.lifecycle.start.migrations import forward_pooler_clients
from cli.commands.tests import test_single_box as _single_box
from cli.commands.tests.test_single_box import Born, assert_conninfo_refused
from cli.database.runtime import CommandRuntime
from cli.database.tests.cli_tests import operator_database as operator_database
from cli.database.tests.command_inputs import command_runtime as command_runtime

configured = _single_box.configured
born = _single_box.born


def _serve_on_loopback(monkeypatch: pytest.MonkeyPatch, born: Born) -> ConfigAuthority:
    point_home(monkeypatch, born.home)
    with (born.home / ".env").open("a") as env_file:
        env_file.write("MEIVA_MACHINE_HOST=localhost\nMEIVA_MACHINE_SERVE_GATEWAY=true\n")
    complete = config.settings if config.settings.profile is None else config.Settings(profile=None)
    return ConfigAuthority(config.settings, complete, born.home / ".env")


def test_a_bearer_only_runner_receives_no_database_login(
    born: Born, monkeypatch: pytest.MonkeyPatch
) -> None:
    bootstrap_authority = _serve_on_loopback(monkeypatch, born)
    served = config.bootstrap_config_values(
        bootstrap_authority,
        provider_key_envs=(
            binding.key_env for binding in build_model_catalog(home=meiva_home()).bindings.values()
        ),
        plugin_cluster_config=plugin_bootstrap_config(home=meiva_home()),
    )
    payload = "".join(served.values())
    for cls in ("gateway", "runner"):
        name, password = born.login(cls)
        assert name not in payload and password not in payload
    endpoint = served["MEIVA_DB_URL"]
    assert urlsplit(endpoint).password is None
    assert_conninfo_refused(endpoint)


def test_a_bundle_whose_login_cannot_be_proven_never_installs(
    born: Born,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    command_runtime: CommandRuntime,
) -> None:
    bootstrap_authority = _serve_on_loopback(monkeypatch, born)
    endpoint = served_db_endpoint(bootstrap_authority)
    runner = (tmp_path / "runner").resolve()
    runner.mkdir(mode=0o700)
    bundle = issue(born.home, runner, endpoint=endpoint)
    pooler.stop_pgbouncer(force=True, home=meiva_home(), timers=SYSTEM_TIMERS)
    with pytest.raises(unit.UnitCapabilityError, match="refuses generation 0"):
        unit.install_bundle(
            runner,
            open_issued(bundle),
            machine=MACHINE,
            served_endpoint=endpoint,
            probe=unit.probe_login,
        )
    assert unit.load_unit_capability(runner) is None
    completion.ensure_pooler(
        born.plane,
        born.record,
        "meiva",
        born.home,
        delivery.active_generation(born.home),
        host=real_commands_host(),
        machine=command_runtime.machine,
        macos=command_runtime.host.platform.system == "darwin",
        timers=SYSTEM_TIMERS,
        environ=command_runtime.config.process_environment(),
    )
    installed = unit.install_bundle(
        runner,
        open_issued(bundle),
        machine=MACHINE,
        served_endpoint=endpoint,
        probe=unit.probe_login,
    )
    assert installed.generation.number == 0
    with psycopg.connect(installed.dsn, prepare_threshold=None, connect_timeout=5) as conn:
        assert conn.execute("SELECT current_user").fetchone() == ("meiva_g0_runner",)
    again = unit.install_bundle(
        runner,
        open_issued(issue(born.home, runner, endpoint=endpoint)),
        machine=MACHINE,
        served_endpoint=endpoint,
        probe=unit.probe_login,
    )
    assert again.generation == installed.generation


def test_forward_census_still_checks_a_live_pooler_after_pooling_is_disabled(born: Born) -> None:
    direct_config = replace(born.plane, pgbouncer_enabled=False)
    assert pooler.converge_pgbouncer(direct_config, born.home) is None
    with (
        psycopg.connect(born.dsn("runner"), application_name="meiva:runner:v10", autocommit=True),
        psycopg.connect(
            born.dsn("runner"), application_name="meiva:runner:v11", autocommit=True
        ) as current,
    ):
        labels = {label for label, _ in forward_pooler_clients(home=born.home)}
        assert {"meiva:runner:v10", "meiva:runner:v11"} <= labels
        admin = delivery.pooler_admin_path(born.home)
        parked = admin.rename(admin.with_suffix(".parked"))
        try:
            with pytest.raises(model.LedgerRefusedError, match="no pooler admin credential"):
                forward_pooler_clients(home=born.home)
        finally:
            _ = parked.rename(admin)
        assert current.execute("SELECT 1").fetchone() == (1,)

    _ = pooler.stop_pgbouncer(force=True, home=born.home, timers=SYSTEM_TIMERS)
    assert forward_pooler_clients(home=born.home) == []
