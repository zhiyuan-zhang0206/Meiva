from __future__ import annotations

from base.log import logger
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from meiva.support.context.extensions import activation


def _emitted_tuples(loguru_records: LogRecords) -> list[tuple[str, str, str, str]]:
    out: list[tuple[str, str, str, str]] = []
    for record in loguru_records.events(activation.PLUGIN_ACTIVATION_EVENT):
        extra = record["extra"]
        out.append(
            (
                str(extra["plugin"]),
                str(extra["surface"]),
                str(extra["identifier"]),
                str(extra["detail"]),
            )
        )
    return out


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

    sink_id = logger.add(
        _raise_sink,
        catch=False,
        filter=lambda record: record["extra"].get("event") == activation.PLUGIN_ACTIVATION_EVENT,
    )
    try:
        activation.record(
            "meiva_memory", "hooks", "before_turn", detail="wrote messages", model="m"
        )
    finally:
        logger.remove(sink_id)
