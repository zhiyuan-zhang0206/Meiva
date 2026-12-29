"""SDK model requests preserve the bound agent workspace across the CLI boundary."""

from dataclasses import replace
from pathlib import Path

import meiva
from base.api_contracts.harness.arp.jsonl import SDKModelRequest, UnderstandRequest
from base.tests.agent_ids import agent_uuid
from meiva.sdk_surface.context.installation.state import Installation
from meiva.sdk_surface.context.installation.tests.installation_holder import held_installation
from meiva.sdk_surface.context.process import process_context
from meiva.tests.fixtures.pin_agent import pin_agent
from meiva_harness.lm.tests.packages.model_owner import model_installation as model_installation
from meiva_harness.lm.tests.packages.model_owner import sdk_model_owner as sdk_model_owner


def test_understand_request_uses_the_bound_identitys_workspace(
    tmp_path: Path, unit_home: Path, sdk_model_owner: Installation
) -> None:
    context_home = tmp_path / "context-home"
    pin_agent(7, meiva_home=unit_home)
    bound = process_context.current_context()
    process_context.unbind_context()
    process_context.bind_context(replace(bound, meiva_home=context_home))
    assert context_home != unit_home

    requests: list[SDKModelRequest] = []

    class Endpoint:
        home = context_home
        catalog = sdk_model_owner.require_catalog()

        def execute(self, request: SDKModelRequest) -> list[str]:
            requests.append(request)
            return ["answer"]

    with held_installation(replace(sdk_model_owner, model_endpoint=Endpoint())):
        assert meiva.understand([{"prompt": "Summarize", "text": "body"}]) == ["answer"]

    (request,) = requests
    assert isinstance(request, UnderstandRequest)
    workspace = context_home / "workspaces" / str(agent_uuid(7))
    assert request.workspace == workspace
    assert request.output_directory == workspace / ".exec_output"
