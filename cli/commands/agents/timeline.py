from __future__ import annotations

import json
from typing import Literal

from base.agents.history.runtime_locators import MAX_BODY_BATCH
from base.cluster.machine import GatewayAccess, gateway_api_base, gateway_auth_headers
from base.host.net import http_dial
from cli.boundary.json_body import response_value


def cmd_agents_timeline(
    access: GatewayAccess,
    agent_id: int,
    limit: int | None = None,
    before_seq: str | None = None,
    *,
    epoch: Literal["previous"] | None = None,
) -> int:
    params: dict[str, int | str] = {"limit": MAX_BODY_BATCH if limit is None else limit}
    if before_seq is not None:
        params["before_seq"] = before_seq
    if epoch is not None:
        params["epoch"] = epoch
    response = http_dial.get(
        f"{gateway_api_base(access.gateway_url)}/api/agents/{agent_id}/timeline/v2",
        params=params,
        headers=gateway_auth_headers(access),
        timeout=30.0,
    )
    response.raise_for_status()
    print(json.dumps(response_value(response), ensure_ascii=False))
    return 0
