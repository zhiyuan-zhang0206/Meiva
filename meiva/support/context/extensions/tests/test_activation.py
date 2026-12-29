from __future__ import annotations

from typing import TYPE_CHECKING

from base.host.boundary.untyped import object_mapping
from base.log import logger
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from meiva.support.context.extensions import activation

if TYPE_CHECKING:
    import loguru


def _emitted_tuples(loguru_records: LogRecords) -> list[tuple[str, str, str, str]]:
    return [
        (
            str(extra["plugin"]),
            str(extra["surface"]),
            str(extra["identifier"]),
            str(extra["detail"]),
        )
        for extra in loguru_records.extras(event=activation.PLUGIN_ACTIVATION_EVENT)
    ]


def test_records_an_attributed_firing(loguru_records: LogRecords) -> None:
    activation.record(
        "meiva_self_evolution", "hooks", "before_turn", detail="wrote messages", model="m"
    )

    assert _emitted_tuples(loguru_records) == [
        ("meiva_self_evolution", "hooks", "before_turn", "wrote messages")
    ]


def test_emit_failure_is_swallowed() -> None:
    def _raise_sink(_message: object) -> None:
        raise RuntimeError("sink down")

    def _matches(record: loguru.Record) -> bool:
        return object_mapping(record["extra"]).get("event") == activation.PLUGIN_ACTIVATION_EVENT

    sink_id = logger.add(_raise_sink, catch=False, filter=_matches)
    try:
        activation.record(
            "meiva_memory", "hooks", "before_turn", detail="wrote messages", model="m"
        )
    finally:
        logger.remove(sink_id)
