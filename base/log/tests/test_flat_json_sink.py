"""base/log — the flat JSON-lines file sink and its rotation bounds (real files)."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import timedelta
from pathlib import Path

import pytest

from base.log import install_stdlib_intercept, logger
from base.log.sinks import (
    HTTP_CLIENT_LOGGER_NAMES,
    RotationPolicy,
    add_flat_json_sink,
    rotated_files_to_remove,
)
from base.log.tests.stdlib_logging import stdlib_logging_isolated

_FIELDS = {"boot_id": "0123abcd", "home": "/srv/host", "release": "rel-0123456789"}
_WIDE = RotationPolicy(size_bytes=20 * 1024 * 1024, keep=10, max_age=timedelta(days=14))
_TS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")


def _lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def _sink(path: Path, rotation: RotationPolicy = _WIDE) -> int:
    return add_flat_json_sink(path, fields=_FIELDS, rotation=rotation)


def test_a_record_is_one_flat_object_with_the_required_keys(tmp_path: Path) -> None:
    path = tmp_path / "logs" / "host.jsonl"
    sink = _sink(path)
    try:
        logger.info("serving <red>{not a field}</red> \\ done")
    finally:
        logger.remove(sink)
    [line] = _lines(path)
    assert list(line) == [
        "ts",
        "pid",
        "boot_id",
        "home",
        "release",
        "level",
        "logger",
        "msg",
    ]
    assert _TS.fullmatch(str(line["ts"]))
    assert line["pid"] == os.getpid()
    assert {key: line[key] for key in _FIELDS} == _FIELDS
    assert line["level"] == "INFO"
    assert line["logger"] == __name__
    assert line["msg"] == "serving <red>{not a field}</red> \\ done"
    assert path.stat().st_mode & 0o777 == 0o600


def test_bound_keys_and_an_exception_appear_only_when_present(tmp_path: Path) -> None:
    path = tmp_path / "host.jsonl"
    sink = _sink(path)
    try:
        logger.bind(agent_id="-").info("unbound")
        logger.bind(agent_id="41", inbox_id=7, trace_id="ab" * 16).warning("bound")
        try:
            _ = 1 // 0
        except ZeroDivisionError:
            logger.exception("failed")
    finally:
        logger.remove(sink)
    unbound, bound, failed = _lines(path)
    assert not {"agent", "inbox_id", "trace_id", "exc"} & set(unbound)
    assert (bound["agent"], bound["inbox_id"], bound["trace_id"]) == ("41", "7", "ab" * 16)
    assert "exc" not in bound
    assert failed["level"] == "ERROR"
    assert "ZeroDivisionError" in str(failed["exc"])
    assert str(failed["exc"]).startswith("Traceback (most recent call last):")


def test_fields_may_not_reuse_a_record_key(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="msg"):
        _ = add_flat_json_sink(tmp_path / "host.jsonl", fields={"msg": "x"}, rotation=_WIDE)


def test_the_file_rotates_at_its_size_and_keeps_the_count_bound(tmp_path: Path) -> None:
    path = tmp_path / "host.jsonl"
    sink = _sink(path, RotationPolicy(size_bytes=600, keep=3, max_age=timedelta(days=14)))
    try:
        for index in range(60):
            logger.info("line {index:03d}", index=index)
    finally:
        logger.remove(sink)
    rotated = sorted(p for p in tmp_path.iterdir() if p != path)
    assert len(rotated) == 3
    assert all(p.stat().st_size <= 600 for p in [path, *rotated])
    newest = [line["msg"] for line in _lines(path)]
    assert newest[-1] == "line 059"


def test_retention_removes_expired_files_then_all_but_the_newest(tmp_path: Path) -> None:
    now = time.time()
    policy = RotationPolicy(size_bytes=1, keep=2, max_age=timedelta(days=14))
    ages_days = {"a": 0.0, "b": 2.0, "c": 3.0, "d": 15.0}
    mtimes = {name: now - age * 86400 for name, age in ages_days.items()}
    assert rotated_files_to_remove(mtimes, policy=policy) == ["d", "c"]
    assert rotated_files_to_remove({}, policy=policy) == []


def test_rotation_deletes_rotated_files_older_than_the_age_bound(tmp_path: Path) -> None:
    path = tmp_path / "host.jsonl"
    stale = tmp_path / "host.2026-11-01_00-00-00_000000.jsonl"
    _ = stale.write_text("{}\n")
    old = time.time() - 15 * 86400
    os.utime(stale, (old, old))
    sink = _sink(path, RotationPolicy(size_bytes=300, keep=10, max_age=timedelta(days=14)))
    try:
        for index in range(10):
            logger.info("line {index}", index=index)
    finally:
        logger.remove(sink)
    assert not stale.exists()
    assert len([p for p in tmp_path.iterdir() if p != path]) >= 1


def test_httpx_and_httpcore_info_is_dropped_and_warning_kept(tmp_path: Path) -> None:
    path = tmp_path / "host.jsonl"
    sink = _sink(path)
    try:
        with stdlib_logging_isolated():
            install_stdlib_intercept()
            for name in HTTP_CLIENT_LOGGER_NAMES:
                logging.getLogger(name).info("HTTP Request: POST /host-local/host-sync")
                logging.getLogger(name).warning("connection reset")
    finally:
        logger.remove(sink)
    assert [(line["logger"], line["msg"]) for line in _lines(path)] == [
        (__name__, "connection reset"),
        (__name__, "connection reset"),
    ]
