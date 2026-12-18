# meiva:note
# The process-wide loguru patcher, installed at the seams that open a process's sinks. It runs
# before every handler, so the human stream, the per-process file sink and the event pipeline all
# see the same masked record -- and on the way to disk only: what the caller saw is unchanged. The
# masking rule for text is `base.log.secret_text.redact_text`, which the persistence boundaries for
# tool output share; this module adds the one rule a record needs beyond its text: a value handed
# in as a mapping is masked by its key's name.
# meiva:link base/log/secret_text.py

from __future__ import annotations

from collections.abc import Mapping
from typing import TypeGuard

import loguru

from base.log.secret_text import REDACTED, redact_text

__all__ = ["install_log_redaction", "redact_record"]

_SECRET_KEYS = frozenset({"token", "secret", "password", "api_key", "apikey", "authorization"})


# meiva:note
# A mapping is rebuilt rather than mutated: the caller that passed it into the log call keeps its
# own object, and the record gets the masked copy. The key rule lives here and not only in the
# string rule, so a value handed in as a mapping is masked by its name without being serialized
# first.
def _redact_mapping(mapping: Mapping[str, object]) -> dict[str, object]:
    return {
        key: REDACTED
        if isinstance(key, str) and key.lower() in _SECRET_KEYS
        else _redact_value(item)
        for key, item in mapping.items()
    }


# meiva:note
# The narrowing `base.host.boundary.json_values` owns for decoded JSON, in the one place `base.log`
# can have it: the root manifest declares `"log" = ["paths"]` and `base.host` declares `base.log`,
# so importing the shared pair would close a cycle. A key that is not a string cannot be a secret
# name, so it keeps its value untouched.
def _is_mapping(value: object) -> TypeGuard[Mapping[object, object]]:
    return isinstance(value, Mapping)


def _is_named_mapping(value: object) -> TypeGuard[Mapping[str, object]]:
    return _is_mapping(value) and all(isinstance(key, str) for key in value)


def _is_sequence(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _redact_value(value: object) -> object:
    if isinstance(value, str):
        return redact_text(value)
    if _is_named_mapping(value):
        return _redact_mapping(value)
    if _is_sequence(value):
        return [_redact_value(item) for item in value]
    return value


# meiva:note
# Mask one record immediately before its handlers run. `record["message"]` is already formatted when
# the call passed arguments, and `record["extra"]` is a fresh mapping per record, so replacing both
# leaves the caller's own objects untouched.
def redact_record(record: loguru.Record) -> None:
    message = record.get("message")
    if isinstance(message, str):
        record["message"] = redact_text(message)
    record["extra"] = _redact_mapping(record["extra"])


# meiva:note
# Make `redact_record` the process-wide patcher. Idempotent: the last call wins and every call
# installs the same function.
def install_log_redaction() -> None:
    _ = loguru.logger.configure(patcher=redact_record)
