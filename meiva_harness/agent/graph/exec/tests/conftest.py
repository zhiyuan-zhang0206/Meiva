from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.cluster.tests.machine_identity import machine_identity as machine_identity
from base.host.env.tests.configuration import setting_values as setting_values
from base.log.tests.log_records import loguru_records as loguru_records
from base.paths.tests.homes import unit_home as unit_home
from meiva.tests.fixtures.sdk import sdk_call_counting as sdk_call_counting
from meiva.tests.fixtures.sdk import sdk_environment as sdk_environment
from meiva.tests.fixtures.sdk import sdk_identity as sdk_identity
from meiva_harness.agent.graph.exec._crop import CropLimits
from meiva_harness.agent.graph.exec.output import OutputLimits
from meiva_harness.lm.tests.packages.model_catalog import add_bindings as add_bindings
from meiva_harness.lm.tests.packages.model_catalog import add_models as add_models
from meiva_harness.lm.tests.packages.model_catalog import model_catalog as model_catalog
from meiva_harness.lm.tests.packages.model_catalog import set_prices as set_prices


@pytest.fixture
def limits(tmp_path: Path) -> OutputLimits:
    return OutputLimits(
        archive_dir=tmp_path / ".exec_output",
        crop=CropLimits(
            exec_output_crop_after_lines=300,
            exec_output_crop_after_chars=65536,
            exec_output_crop_after_bytes=65536,
            exec_output_crop_head_lines=25,
            exec_output_crop_tail_lines=25,
            exec_output_crop_archive_max_bytes=16777216,
        ),
        timeout_seconds=60,
        max_chars=30_000,
    )


@pytest.fixture
def output_now() -> datetime:
    return datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
