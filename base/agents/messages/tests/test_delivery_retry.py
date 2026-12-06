"""Database delivery and connection retries share transport classification."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import psycopg
import pytest
from psycopg_pool import PoolTimeout

from base.agents.messages.delivery.retry_io import retryable_database_error
from base.db.errors import retryable_connection_error
from base.db.protocols import RestoreAbandonedError

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PROBE = Path(__file__).with_name("delivery_retry_probe.py")


class _OperationalSubclass(psycopg.OperationalError):
    pass


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (psycopg.OperationalError("disconnected"), True),
        (psycopg.errors.ConnectionFailure("class 08"), True),
        (RestoreAbandonedError("client restore deadline"), True),
        (_OperationalSubclass("no SQLSTATE"), False),
        (psycopg.errors.UniqueViolation("duplicate"), False),
        (psycopg.errors.QueryCanceled("statement timeout"), False),
    ],
)
def test_delivery_matches_connection_transport_classification(
    error: Exception, retryable: bool
) -> None:
    assert retryable_connection_error(error) is retryable
    assert retryable_database_error(error) is retryable


def test_pool_admission_timeout_is_retryable_for_delivery() -> None:
    error = PoolTimeout("no connection borrowed")
    assert retryable_database_error(error)
    assert not retryable_connection_error(error)


def test_gateway_response_policy_stays_importable_with_the_driver_blocked() -> None:
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-B", str(_PROBE), str(_REPO_ROOT)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "driver confined" in result.stdout
