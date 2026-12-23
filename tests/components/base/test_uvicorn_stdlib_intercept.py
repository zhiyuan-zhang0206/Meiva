"""`uvicorn` stdlib logging flows through `_StdlibInterceptHandler`.

Bug: the gateway's `uvicorn.run(...)` used uvicorn's default `log_config`
(`LOGGING_CONFIG`), whose `dictConfig` clobbered the root-handler install
(`_StdlibInterceptHandler`) that `init_gateway_process` set up. uvicorn's own
records — most importantly the unhandled-ASGI-exception traceback
("Exception in ASGI application ...") — then went to a bare stderr handler:
only the pane, lost forever when the session was recreated. A memory
search 500's gateway-side traceback was unforensicable.

Fix: `uvicorn.run(..., log_config=None)` leaves the logging system alone, so
`uvicorn.error` propagates to the root intercept handler and reaches the
loguru sinks (gateway.log + the event stream). `install_stdlib_intercept` gates
`uvicorn.access` to WARNING — per-request INFO would otherwise flood the file
sink and the event stream.
"""

import ast
import logging
import logging.config
from collections.abc import Iterator
from pathlib import Path

import pytest
import uvicorn
from uvicorn.config import LOGGING_CONFIG

from base.log import install_stdlib_intercept
from base.log.tests.log_records import LogRecords

_REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _reset_uvicorn_levels() -> Iterator[None]:
    yield
    logging.getLogger("uvicorn.access").setLevel(logging.NOTSET)
    logging.getLogger("uvicorn.error").setLevel(logging.NOTSET)


def test_intercept_restores_uvicorn_propagation_after_default_config(
    loguru_records: LogRecords,
) -> None:
    """A prior default Uvicorn config must not bypass the root intercept.

    Uvicorn's default ``LOGGING_CONFIG`` sets ``uvicorn.propagate = False``.
    Its error child then emits only to Uvicorn's stderr handler unless the
    intercept restores propagation after replacing the root handler.
    """
    logging.config.dictConfig(LOGGING_CONFIG)
    install_stdlib_intercept()
    logging.getLogger("uvicorn.error").error("Uvicorn error after default config")
    assert any(
        r["level"].name == "ERROR" and "Uvicorn error after default config" in r["message"]
        for r in loguru_records
    )


def test_intercept_resets_uvicorn_error_level_after_default_config(
    loguru_records: LogRecords,
) -> None:
    """A prior Uvicorn Config must not leave uvicorn.error at CRITICAL.

    ``Config.__init__`` applies Uvicorn's logging config immediately, including
    the requested critical level. The intercept must restore the root INFO
    floor so an unhandled-ASGI-exception ERROR reaches loguru.
    """

    async def asgi_app(_scope: object, _receive: object, _send: object) -> None:
        pass

    uvicorn.Config(asgi_app, log_level="critical")
    install_stdlib_intercept()
    assert logging.getLogger("uvicorn.error").getEffectiveLevel() <= logging.INFO
    logging.getLogger("uvicorn.error").error("Uvicorn error after critical config")
    assert any(
        r["level"].name == "ERROR" and "Uvicorn error after critical config" in r["message"]
        for r in loguru_records
    )


def _assert_uvicorn_config_passes_log_config_none(path: Path) -> None:
    src = path.read_text()
    tree = ast.parse(src)
    found: list[ast.keyword] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "Config"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "uvicorn"
        ):
            found = [keyword for keyword in node.keywords if keyword.arg == "log_config"]
            break
    assert found, f"uvicorn.Config call not found in {path.relative_to(_REPO_ROOT)}"
    assert len(found) == 1
    assert isinstance(found[0].value, ast.Constant) and found[0].value.value is None


def test_memory_search_daemon_uvicorn_config_passes_log_config_none() -> None:
    """The daemon must preserve the process-level Uvicorn logging setup."""
    _assert_uvicorn_config_passes_log_config_none(
        _REPO_ROOT / "meiva_meta_harness" / "derived" / "memory_search" / "daemon.py"
    )
