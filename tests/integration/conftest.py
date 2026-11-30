from pathlib import Path

import pytest

from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config.tests.config_authority import config_authority as config_authority
from base.log.tests.log_records import loguru_records as loguru_records
from base.paths.tests.homes import unit_home as unit_home
from meiva.tests.fixtures.sdk import sdk_environment as sdk_environment
from meiva.tests.fixtures.sdk import sdk_identity as sdk_identity
from meiva.tests.fixtures.sdk import sdk_metering as sdk_metering
from tests._test_env_file import rewrite_line
from tests.fixtures.env_bootstrap import TEST_MEIVA_HOME


@pytest.fixture
def exec_data_plane(unit_home: Path, db_url: str, redis_url: str) -> None:
    env = unit_home / ".env"
    _ = env.write_bytes((TEST_MEIVA_HOME / ".env").read_bytes())
    rewrite_line(env, "MEIVA_DB_URL", db_url)
    rewrite_line(env, "MEIVA_REDIS_URL", redis_url)
