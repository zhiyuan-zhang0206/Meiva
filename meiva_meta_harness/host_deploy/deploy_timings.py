"""Per-stage deploy timing records shared by the prepare, activate and prune legs.

Each leg of a rollout owns a ``StageRecorder``. Recorded stages land in three places so a slow
update can be diagnosed from any of them: the ``stages``/``timings`` keys of
``state/deploy-runs/<release_id>.json``, the append-only ``<release_id>.events.jsonl`` stream, and
timestamped log lines.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from base.host.boundary.json_values import is_object_dict, is_object_list

from .contracts import Clock, Monotonic
from .fs_ops import read_deploy_status, write_text_atomic

_log = logging.getLogger(__name__)

EVENTS_SUFFIX: Final[str] = ".events.jsonl"

StageRecord = dict[str, object]


def iso_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def events_path_for(status_path: Path) -> Path:
    return status_path.with_suffix(EVENTS_SUFFIX)


class StageRecorder:
    """Thread-safe stage timer for one release; writes local events and logs."""

    def __init__(
        self,
        *,
        release_id: str,
        leg: str,
        clock: Clock,
        monotonic: Monotonic,
        status_path: Path | None = None,
    ) -> None:
        self.release_id = release_id
        self.leg = leg
        self._clock = clock
        self._monotonic = monotonic
        self._status_path = status_path
        self._lock = threading.Lock()
        self._stages: list[StageRecord] = []

    @contextmanager
    def stage(
        self, name: str, *, leg: str | None = None, **meta: object
    ) -> Generator[dict[str, object]]:
        """Time a block. The body may mutate the yielded dict (``status`` or metadata keys)."""
        info: dict[str, object] = dict(meta)
        started = self._clock()
        t0 = self._monotonic()
        eff_leg = self.leg if leg is None else leg
        self._event(
            {"event": "stage_start", "leg": eff_leg, "name": name, "at": iso_utc(started), **meta}
        )
        try:
            yield info
        except BaseException as exc:
            info["error"] = str(exc)[:500]
            self._finish(name, eff_leg, started, t0, "failed", info)
            raise
        status = str(info.pop("status", "ok"))
        self._finish(name, eff_leg, started, t0, status, info)

    def add(
        self,
        name: str,
        *,
        duration_s: float,
        leg: str | None = None,
        status: str = "ok",
        **meta: object,
    ) -> None:
        """Record a stage measured elsewhere, ending now."""
        ended = self._clock()
        eff_leg = self.leg if leg is None else leg
        self._record(name, eff_leg, ended, max(0.0, duration_s), status, dict(meta))

    def _finish(
        self,
        name: str,
        leg: str,
        started: datetime,
        t0: float,
        status: str,
        meta: dict[str, object],
    ) -> None:
        duration = max(0.0, self._monotonic() - t0)
        self._record(name, leg, self._clock(), duration, status, meta, started=started)

    def _record(
        self,
        name: str,
        leg: str,
        ended: datetime,
        duration_s: float,
        status: str,
        meta: dict[str, object],
        *,
        started: datetime | None = None,
    ) -> None:
        begun = started if started is not None else ended - timedelta(seconds=duration_s)
        record: StageRecord = {
            "leg": leg,
            "name": name,
            "started_at": iso_utc(begun),
            "ended_at": iso_utc(ended),
            "duration_s": round(duration_s, 3),
            "status": status,
            "meta": meta,
        }
        with self._lock:
            self._stages.append(record)
        _log.info("stage %s/%s %s in %.3fs %s", leg, name, status, duration_s, meta or "")
        self._event({"event": "stage_end", **record})

    def _event(self, payload: Mapping[str, object]) -> None:
        line = json.dumps({"release_id": self.release_id, **payload}, sort_keys=True)
        if self._status_path is None:
            return
        try:
            path = events_path_for(self._status_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                _ = handle.write(line + "\n")
        except OSError:
            _log.debug("events append failed", exc_info=True)

    def stages(self) -> list[StageRecord]:
        with self._lock:
            return list(self._stages)

    def flush(
        self,
        *,
        extra: Mapping[str, object] | None = None,
        stages: list[StageRecord] | None = None,
    ) -> None:
        """Merge recorded stages (or the given ones) and ``extra`` keys into the status JSON."""
        if self._status_path is None:
            return
        merge_into_status(
            self._status_path, self.stages() if stages is None else stages, extra=extra
        )


def summarize_timings(stages: list[StageRecord]) -> dict[str, float]:
    """Flat ``<name>_s`` totals; same-named stages (one per component) are summed."""
    totals: dict[str, float] = {}
    for stage in stages:
        duration = stage.get("duration_s")
        if isinstance(duration, int | float):
            key = f"{stage['name']}_s"
            totals[key] = round(totals.get(key, 0.0) + float(duration), 3)
    return totals


def merge_into_status(
    status_path: Path,
    stages: list[StageRecord],
    *,
    extra: Mapping[str, object] | None = None,
) -> None:
    doc = read_deploy_status(status_path) or {}
    prior = doc.get("stages")
    merged: list[StageRecord] = (
        [s for s in prior if is_object_dict(s)] if is_object_list(prior) else []
    )
    fresh = {(str(s["leg"]), str(s["name"]), str(s["started_at"])) for s in stages}
    merged = [
        s
        for s in merged
        if (str(s.get("leg")), str(s.get("name")), str(s.get("started_at"))) not in fresh
    ]
    merged.extend(stages)
    doc["stages"] = merged
    doc["timings"] = summarize_timings(merged)
    if extra:
        doc.update(extra)
    write_text_atomic(status_path, json.dumps(doc, indent=2) + "\n")
