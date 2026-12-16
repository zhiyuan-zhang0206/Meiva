import sys
from pathlib import Path

import pytest

from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import ConfigBoot
from base.config.tests.configuration import snapshot_process_config
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.host.proc import run_bounded
from meiva.boot import clients_over, derived_clients
from meiva.boot_external import harness_database_factory

_CHILD = Path(__file__).with_name("child_gateway_credentials.py")


@pytest.fixture
def config_boot() -> ConfigBoot:
    return snapshot_process_config()


# meiva:note
# The SDK boot builds no database or Redis client of its own: the clients it derives refuse both
# before anything is dialled, even when the configuration names a cluster database and Redis.
def test_sdk_clients_carry_no_database_and_no_redis(
    db_url: str, redis_url: str, config_boot: ConfigBoot
) -> None:
    config_boot.set_field("db_url", db_url)
    config_boot.set_field("redis_url", redis_url)
    clients = derived_clients(config_boot, ConfiguredMachineIdentity(config_boot))
    try:
        assert not clients.has_database
        with pytest.raises(RuntimeError, match="no database handle factory"):
            clients.sql.execute("SELECT 1")
        with pytest.raises(RuntimeError, match="no Redis client factory"):
            clients.redis.ping()
    finally:
        clients.close()


def test_a_root_that_hands_over_a_database_gets_it_and_the_default_does_not(
    db_url: str,
    config_boot: ConfigBoot,
    database_gate: ProcessDbGate,
) -> None:
    database = Database.from_settings(gate=database_gate)
    machine = ConfiguredMachineIdentity(config_boot)
    custom = clients_over(config_boot, machine, lambda: database)
    default = derived_clients(config_boot, machine)
    try:
        assert custom.has_database
        assert custom.sql.execute("SELECT 44").fetchone() == (44,)
        with pytest.raises(RuntimeError, match="no database handle factory"):
            default.sql.execute("SELECT 1")
    finally:
        custom.close()
        default.close()


# meiva:note
# The external harness attachment's database factory reads the URL at first use: an empty URL is
# refused before any dial, a URL set after the clients were built is the one dialled, and the
# clients read it again after they close.
def test_harness_database_resolves_after_overlay_and_again_after_close(
    db_url: str, config_boot: ConfigBoot
) -> None:
    machine = ConfiguredMachineIdentity(config_boot)
    config_boot.set_field("db_url", "")
    clients = clients_over(
        config_boot, machine, harness_database_factory(config=config_boot, machine=machine)
    )
    try:
        with pytest.raises(RuntimeError, match="MEIVA_DB_URL not set"):
            clients.sql.execute("SELECT 1")
        clients.close()
        config_boot.set_field("db_url", db_url)
        assert clients.sql.execute("SELECT 43").fetchone() == (43,)
        clients.close()
        config_boot.set_field("db_url", "")
        with pytest.raises(RuntimeError, match="MEIVA_DB_URL not set"):
            clients.sql.execute("SELECT 1")
    finally:
        clients.close()


# meiva:note
# The child's gateway client reads the endpoint the description carries and the credential the
# environment holds at the moment of first use, and again after its clients close. The
# environment is the child's own, so the scenario runs in a real interpreter that changes it.
def test_child_uses_description_endpoint_and_credentials_at_first_use() -> None:
    result = run_bounded(
        [sys.executable, "-I", str(_CHILD)], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr


def test_process_boot_builds_no_connection_stack(pytester: pytest.Pytester) -> None:
    code = (
        "import sys, importlib, threading\n"
        "import meiva\n"
        "image = meiva._LOADED_IMAGE\n"
        "assert 'base.db' not in sys.modules\n"
        "assert 'meiva.sdk_surface.extensions' not in sys.modules\n"
        "assert 'base.packages.plugins.loading.registry' not in sys.modules\n"
        "assert not getattr(meiva, '__plugin_installation__', None)\n"
        "assert not [t for t in threading.enumerate() if t is not threading.main_thread()]\n"
        "importlib.reload(meiva)\n"
        "assert meiva._LOADED_IMAGE is image\n"
        "assert 'base.db' not in sys.modules\n"
        "from meiva.boot import derived_clients, context_from_description\n"
        "before = set(sys.modules)\n"
        "from base.cluster.machine.configured import ConfiguredMachineIdentity\n"
        "from base.config import ConfigBoot\n"
        "owner = ConfigBoot()\n"
        "derived_clients(owner, ConfiguredMachineIdentity(owner))\n"
        "context_from_description({'identity': {'agent_id': 17, 'owns_loop': True, "
        "'actor': None}, 'gateway_url': 'http://gateway.test'}, config=owner)\n"
        "print(sorted(m for m in ('psycopg', 'psycopg_pool', 'redis', 'httpx', 'langchain_core') "
        "if m in sys.modules and m not in before))\n"
    )
    proc = pytester.run(sys.executable, "-I", "-c", code, timeout=120)
    assert proc.ret == 0, proc.stderr.str()
    proc.stdout.fnmatch_lines(["[]"])


# meiva:note
# Process clients built over an unprepared configuration owner read nothing at construction:
# the owner captures the environment on the first configuration read, once, without delivering
# or mutating it, and a closed set rebuilds from the same capture.
def test_clients_over_an_unprepared_owner_capture_only_on_first_read(
    pytester: pytest.Pytester,
) -> None:
    code = """
import os
from base.agents.context.gateway_client.transport import GatewayTransportInputs
from meiva.boot import derived_clients
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import ConfigBoot

owner = ConfigBoot()
before = dict(os.environ)
clients = derived_clients(owner, ConfiguredMachineIdentity(owner))
inputs = clients.get(GatewayTransportInputs)
assert not owner.prepared
assert inputs.max_retries_reader() > 0
assert owner.prepared
captured = owner.environment
assert inputs.retry_delay_reader() >= 0
assert inputs.memory_deadline_reader() > 0
assert owner.environment is captured
assert dict(os.environ) == before
clients.close()
assert clients.get(GatewayTransportInputs).max_retries_reader() > 0
assert owner.environment is captured
assert dict(os.environ) == before
clients.close()
"""
    result = pytester.run(sys.executable, "-I", "-c", code, timeout=30)
    assert result.ret == 0, result.stderr.str()


def test_gateway_clients_keep_independent_live_config_and_rebuild_credentials(
    config_boot: ConfigBoot,
) -> None:
    second = snapshot_process_config()
    config_boot.set_field("gateway_url", "http://first.test/")
    second.set_field("gateway_url", "http://second.test/")
    config_boot.set_field("cluster_secret", "first-secret")
    second.set_field("cluster_secret", "second-secret")
    first_clients = derived_clients(config_boot, ConfiguredMachineIdentity(config_boot))
    second_clients = derived_clients(second, ConfiguredMachineIdentity(second))
    try:
        first_gateway = first_clients.gateway
        second_gateway = second_clients.gateway
        assert str(first_gateway.base_url).rstrip("/") == "http://first.test"
        assert str(second_gateway.base_url).rstrip("/") == "http://second.test"
        assert first_gateway.headers["Authorization"] == "Bearer first-secret"
        assert second_gateway.headers["Authorization"] == "Bearer second-secret"
        first_clients.close()
        config_boot.set_field("cluster_secret", "first-updated")
        assert first_clients.gateway.headers["Authorization"] == "Bearer first-updated"
        assert second_clients.gateway is second_gateway
        assert second_gateway.headers["Authorization"] == "Bearer second-secret"
    finally:
        first_clients.close()
        second_clients.close()
