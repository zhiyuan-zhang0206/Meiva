"""A Native agent whose model credential is missing fails its turn visibly, naming the variable."""

import os
import sys
from pathlib import Path

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.clock.tests.seeded_rng import seeded_rng
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    signed_origin,
    verify_document,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    NativeConfig,
    NodeConfig,
    SignedDocument,
)
from services.agent_runner.agent_host.invocation.host_runtime.credentials import (
    read_host_credentials,
)
from services.agent_runner.agent_host.invocation.host_runtime.native import (
    NativeModelUnavailable,
    native_graphs,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnFailure,
    HostTurnInput,
    HostTurnResult,
    HostTurnStatus,
)

from .host_fixture import fixed_now, fixture_host, submit_chat

_MODEL = "claude-haiku-4-5-20251001"


def _config(home: Path) -> NodeConfig:
    genesis, origin = signed_membership(), signed_origin()
    workspace = home.parent / "workspace"
    workspace.mkdir()
    return NodeConfig(
        node="mini",
        cluster=CLUSTER,
        operator_key=public_key(KEYS["operator"]).hex(),
        genesis_digest=verify_document(genesis).revision.digest,
        membership=[
            SignedDocument(
                payload=genesis.signing_bytes().decode(), signature=genesis.signature.hex()
            )
        ],
        agents=[
            AgentConfig(
                agent=AGENT,
                workspace=workspace,
                activate=True,
                harness=Harness.MEIVA,
                model=_MODEL,
                native=NativeConfig(
                    thread_id=42, delivery="prefix", model_credentials_from_runner=True
                ),
                placement=[
                    SignedDocument(
                        payload=origin.signing_bytes().decode(), signature=origin.signature.hex()
                    )
                ],
            )
        ],
        port=1,
        local_token_file=home / "not-used",
    )


async def test_a_missing_model_key_fails_one_turn_naming_the_variable(tmp_path: Path) -> None:
    home = tmp_path.resolve() / "home"
    home.mkdir()
    writes = fixture_host(home)
    graph = native_graphs(
        _config(home),
        home=home,
        executable=sys.executable,
        environ={},
        rng=seeded_rng(),
        runner_provider_environment={},
        timezone="UTC",
    )[AGENT]

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        return await graph.execute(turns, turn, home=home, clock=system_clock())

    turns = HostTurnExecutor(writes, execute, fixed_now)
    inbox_id = submit_chat(writes, "hello")

    failed = await turns.run_next(AGENT)

    assert failed is not None and failed.inbox_id == inbox_id
    assert (failed.status, failed.failure_reason) == (
        HostTurnStatus.FAILED,
        HostTurnFailure.NOT_SUBMITTED,
    )
    assert failed.failure_detail == (
        f"missing model credential ANTHROPIC_API_KEY for {_MODEL}; "
        f"write it to {home / 'credentials' / 'ANTHROPIC_API_KEY'}"
    )
    assert turns.read(AGENT, inbox_id) == failed, "the detail is durable on the turn record"
    assert await turns.run_next(AGENT) is None, "no retry until new input arrives"


async def test_a_provider_key_file_is_the_native_model_credential(tmp_path: Path) -> None:
    home = tmp_path.resolve() / "home"
    home.mkdir()
    directory = home / "credentials"
    directory.mkdir(mode=0o700)
    key_file = directory / "ANTHROPIC_API_KEY"
    _ = key_file.write_text("fixture-provider-key\n")
    key_file.chmod(0o600)
    credentials = read_host_credentials(home, uid=os.geteuid(), launch_environ={})

    graph = native_graphs(
        _config(home),
        home=home,
        executable=sys.executable,
        environ={},
        rng=seeded_rng(),
        runner_provider_environment=credentials.provider_keys(),
        timezone="UTC",
    )[AGENT]

    assert not isinstance(graph.llm, NativeModelUnavailable)
