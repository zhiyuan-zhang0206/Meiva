from __future__ import annotations

import json

from base.daemon.health_schema import DEGRADED, DOWN, OK, component, render


def test_render_uses_component_worst_state_and_explains_it() -> None:
    status, body = render(
        {"name": "scheduler", "home": "/var/meiva"},
        [
            component("loop", OK, progress="serving"),
            component("backup", DEGRADED, detail="dump failed"),
            component("replica", DOWN),
        ],
    )

    assert status == 503
    assert json.loads(body) == {
        "name": "scheduler",
        "home": "/var/meiva",
        "status": "degraded",
        "readiness": "degraded",
        "components": [
            {"name": "loop", "status": "ok", "progress": "serving"},
            {"name": "backup", "status": "degraded", "detail": "dump failed"},
            {"name": "replica", "status": "down"},
        ],
        "degraded_reasons": ["backup: dump failed", "replica: down"],
    }
