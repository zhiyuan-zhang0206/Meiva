from __future__ import annotations

from typing import Literal

from loguru import logger

from base.telemetry.delivery.reporting import report_sink_failure

PLUGIN_ACTIVATION_EVENT = "plugin_activation"

SurfaceId = Literal["hooks", "sdkWraps", "systemPromptSections", "compactReminderSections"]


def record(
    feature: str | None,
    surface: SurfaceId,
    identifier: str,
    *,
    detail: str = "",
    model: str,
) -> None:
    if feature is None:
        return
    try:
        emit(feature, surface, identifier, detail, model)
    except Exception as exc:
        report_sink_failure("plugin_activation recording (activation events are dropped)", exc)


def emit(feature: str, surface: SurfaceId, identifier: str, detail: str, model: str) -> None:
    logger.bind(
        event=PLUGIN_ACTIVATION_EVENT,
        plugin=feature,
        surface=surface,
        identifier=identifier,
        detail=detail,
        model=model,
    ).info("plugin_activation")
