import time
from contextlib import AbstractContextManager
from pathlib import Path
from sqlite3 import Connection

import pytest

from base.cluster.authority.peer_contract.legacy_aliases import legacy_alias_payload
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    verify_document,
)
from services.agent_runner.agent_host.invocation.host_runtime import provision as provision_module
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    LegacyAliasConfig,
    NodeConfig,
    SignedDocument,
)
from services.agent_runner.agent_host.invocation.host_runtime.provision import provision
from services.agent_runner.agent_host.invocation.host_runtime.tests.test_sdk_authority import _owner


def test_second_provision_opens_no_write_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path.resolve()
    writes = _owner(home)
    genesis = signed_membership()
    cut = "a" * 64
    payload = legacy_alias_payload(CLUSTER, cut, [(42, AGENT)])
    config = NodeConfig(
        node="mini",
        cluster=CLUSTER,
        operator_key=public_key(KEYS["operator"]).hex(),
        genesis_digest=verify_document(genesis).revision.digest,
        membership=[
            SignedDocument(
                payload=genesis.signing_bytes().decode(), signature=genesis.signature.hex()
            )
        ],
        agents=[],
        port=1,
        local_token_file=home / "not-used",
        legacy_aliases=LegacyAliasConfig(
            source_sha256=cut,
            document=SignedDocument(
                payload=payload.decode(), signature=KEYS["operator"].sign(payload).hex()
            ),
        ),
    )
    first = provision(writes, config, home=home, user_home=home)
    opened: list[Path] = []
    real = provision_module.write_transaction

    def counting(
        database: Path, *, darwin: bool, timeout_s: float
    ) -> AbstractContextManager[Connection]:
        opened.append(database)
        return real(database, darwin=darwin, timeout_s=timeout_s)

    monkeypatch.setattr(provision_module, "write_transaction", counting)
    started = time.perf_counter()
    second = provision(writes, config, home=home, user_home=home)
    elapsed = time.perf_counter() - started
    assert opened == []
    assert second.aliases is not None and second.aliases.digest == (
        first.aliases.digest if first.aliases else None
    )
    assert second.trust.revision == first.trust.revision
    assert elapsed < 1.0
