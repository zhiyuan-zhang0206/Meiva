# meiva:note
# The alert webhook the rendered Grafana tree names is reachable on a real listener.
#
# The rendered alert webhook is POSTed to a listener on port 0 standing in for the gateway. Which
# URL a configuration yields is decided in `plans/lgtm/urls.py` and tested there; this case proves
# the rendered value is dialable, with and without a remote observatory.

from __future__ import annotations

from dataclasses import replace
from urllib.parse import urlsplit

import httpx
import pytest

from cli.commands.observability.plans.observability_config import AlertWebhookInputs
from cli.commands.observability.tests.lgtm.lgtm_harness import LgtmUnit, lgtm_unit
from cli.commands.observability.tests.lgtm.lgtm_harness import (
    operator_pipeline as operator_pipeline,
)
from cli.commands.observability.tests.observability_inputs import lgtm_settings, observability
from cli.commands.observability.tests.scripted_http import Reply, serve
from cli.database.tests.command_inputs import command_runtime as command_runtime

__all__ = ["lgtm_unit"]


@pytest.mark.parametrize("observatory", ["", "http://observatory.test"])
def test_the_rendered_webhook_reaches_the_gateway_listener(
    lgtm_unit: LgtmUnit, observatory: str
) -> None:
    with serve({"/api/alerts": Reply(status=204)}) as gateway:
        port = urlsplit(gateway.url).port
        assert port is not None
        settings = replace(
            lgtm_settings(observability=observability(observability_url=observatory)),
            webhook=AlertWebhookInputs(gateway_url=gateway.url, gateway_port=port),
        )

        lgtm_unit.render(settings=settings)
        webhook = str(lgtm_unit.runtime_env()["MEIVA_ALERTS_WEBHOOK_URL"])

        # meiva:note
        # Identity is asserted before dialing: even a regressed renderer must never send this
        # private test to the operator's default ports.
        assert (
            webhook == f"{gateway.url}/api/alerts"
            if observatory
            else f"http://127.0.0.1:{port}/api/alerts"
        )
        with httpx.Client(trust_env=False, timeout=3) as client:
            assert client.post(webhook).status_code == 204

    assert [request.path for request in gateway.received] == ["/api/alerts"]
