"""Plugin status-card declarations — GET /api/ui/contributions.

Returns the merged, plugin-attributed status card declarations (`stats` and
`statsFace`) of the cluster's enabled plugins so the console's status panel can
join them against runtime `plugin_stats` rows.

A manifest that no longer validates is a 500 naming the plugin, not a plugin
silently dropped from the list — the install gate already validated it, so a
manifest that fails here means the on-disk copy changed under the cluster.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from base.packages.plugins.loading.ui_declarations import (
    InvalidPluginManifestError,
    enabled_plugin_ui,
    stat_cards,
)
from gateway.extensions.schemas import (
    UiContributionsResponse,
    UiStatContribution,
)
from gateway.http.config import gateway_state

router = APIRouter()


@router.get("/api/ui/contributions")
def get_ui_contributions(request: Request) -> UiContributionsResponse:
    """Status-panel card declarations from the cluster's enabled plugins."""
    stats: list[UiStatContribution] = []
    home = gateway_state(request).gateway_process.home
    try:
        declarations = enabled_plugin_ui(home=home)
    except InvalidPluginManifestError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    for declaration in declarations:
        stats.extend(
            UiStatContribution(plugin=card.plugin, id=card.id, label=card.label)
            for card in stat_cards(declaration, home=home)
        )
    return UiContributionsResponse(stats=stats)
