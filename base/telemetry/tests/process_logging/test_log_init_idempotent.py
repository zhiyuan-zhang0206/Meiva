"""`base.telemetry.process_logging.init_*` init functions idempotent protection.

Bug origin: `logger.add()` not idempotent, adds sink each time → same path multiple handlers → fd accumulation. Watchdog daemon runs 6 healthcheck.main() every 60s, each calls ``init_gateway_process()`` → ~1000 fds per hour then OSError errno 24.

Guard makes repeated calls silent skip, consistent with the init functions' docstring "call once at startup" contract.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from uuid import UUID

import pytest

import base.log.process as slog
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.proc import run_bounded
from base.log.sinks import FILE_SINK_SIZE_LIMIT

_PROCESS_LOGGING = Path(__file__).with_name("_process_logging_child.py")


def _json_dict(raw: str) -> dict[str, object]:
    decoded = object_of(json.loads, raw)
    assert is_object_dict(decoded)
    return decoded


def _record_list(value: object) -> list[dict[str, object]]:
    assert is_object_list(value)
    records: list[dict[str, object]] = []
    for item in value:
        assert is_object_dict(item)
        records.append(item)
    return records


@pytest.mark.parametrize(
    ("role", "filename", "service_started"),
    [
        ("subprocess", f"agent-{UUID(int=17)}.log", False),
        ("gateway", "restarter.log", True),
        ("cross-role", "restarter.log", True),
    ],
)
def test_process_logging_opens_each_sink_once(
    tmp_path: Path, role: str, filename: str, service_started: bool
) -> None:
    child = run_bounded(
        [sys.executable, "-I", str(_PROCESS_LOGGING), role, str(tmp_path)],
        env={**os.environ, "MEIVA_HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert child.returncode == 0, child.stderr
    result = _json_dict(child.stdout)
    assert result["new_threads"] == [], "process sinks must not allocate enqueue workers"
    files = result["files"]
    assert is_object_dict(files)
    assert set(files) == {filename}
    records = _record_list(files[filename])
    assert sum(record["message"] == "idempotency-probe" for record in records) == 1
    assert child.stderr.count("idempotency-probe") == (0 if role == "subprocess" else 1)
    _assert_service_started(records, filename, service_started)


# meiva:note
# The file follows the home the entry hands in, not the process's ambient home: the child's
# `MEIVA_HOME` is one directory and the entry names another, and only the named one gets a log.
def test_the_log_file_follows_the_home_the_entry_hands_in(tmp_path: Path) -> None:
    ambient = tmp_path / "ambient"
    ambient.mkdir()
    explicit = tmp_path / "explicit"
    explicit.mkdir()

    child = run_bounded(
        [sys.executable, "-I", str(_PROCESS_LOGGING), "gateway", str(explicit)],
        env={**os.environ, "MEIVA_HOME": str(ambient)},
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert child.returncode == 0, child.stderr
    files = _json_dict(child.stdout)["files"]
    assert is_object_dict(files)
    assert set(files) == {"restarter.log"}
    assert (explicit / "logs" / "restarter.log").is_file()
    assert list((ambient / "logs").glob("*.log")) == []


def _assert_service_started(
    records: list[dict[str, object]], filename: str, service_started: bool
) -> None:
    starts = [
        record
        for record in records
        if is_object_dict(record["extra"]) and record["extra"].get("event") == "service_started"
    ]
    assert len(starts) == int(service_started)
    if service_started:
        extra = starts[0]["extra"]
        assert is_object_dict(extra)
        assert extra["name"] == filename.removesuffix(".log")
        assert extra["sha"] == "test-image"
        assert extra["host"] == "test-host"
        pid = extra["pid"]
        assert isinstance(pid, int) and not isinstance(pid, bool) and pid > 0


def test_file_sink_rotates_and_expires(tmp_path: Path) -> None:
    path = tmp_path / "x.log"
    with path.open("wb") as log:
        log.truncate(FILE_SINK_SIZE_LIMIT + 1)
    expired = tmp_path / "x.2000-01-01_00-00-00_000001.log"
    expired.write_text("expired record")
    old = time.time() - 9 * 24 * 60 * 60
    os.utime(expired, (old, old))
    sink_id = slog.add_file_sink(path)
    try:
        slog.logger.warning("rotation-probe")
        record = _json_dict(path.read_text())["record"]
        assert is_object_dict(record) and record["message"] == "rotation-probe"
        assert not expired.exists()
        assert any(
            rotated.stat().st_size > FILE_SINK_SIZE_LIMIT for rotated in tmp_path.glob("x.*.log")
        )
    finally:
        slog.logger.remove(sink_id)


# ─── owner-only log files (audit round-2 up-security-trust P1-1) ───────────


def test_add_file_sink_tightens_permissions(tmp_path: Path) -> None:
    """Log files carry full agent exec output, so add_file_sink makes the
    logs dir 0700 and the file 0600 — content must not be world-readable even
    under a permissive umask."""
    log_path = tmp_path / "logs" / "agent-1.log"
    sink_id = slog.add_file_sink(log_path)
    try:
        assert (log_path.parent.stat().st_mode & 0o777) == 0o700
        assert (log_path.stat().st_mode & 0o777) == 0o600
    finally:
        slog.logger.remove(sink_id)
        log_path.unlink()
