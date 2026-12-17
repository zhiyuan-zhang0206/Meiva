# meiva:link docs/conventions/data/host-state-placement.md
"""The `host.json` node bootstrap: its closed key set, derived fields and the shrunk form."""

from __future__ import annotations

from pathlib import Path
from typing import Final

from pydantic import TypeAdapter

from base.host.host_bootstrap import DEFAULT_HOST_PORT, default_local_token_file

from .registry_store import REGISTRY_FIELDS
from .retired_schedule_config import without_retired_node_config

_JSON_OBJECT = TypeAdapter(dict[str, object])
# The node bootstrap: what must be known before host.db opens, what deploy tooling reads while the
# host is down, or what an older release reads on rollback. The running host never writes it.
HOST_BOOTSTRAP_FIELDS: Final[tuple[str, ...]] = (
    "node",
    "cluster",
    "operator_key",
    "genesis_digest",
    "claude",
    "codex",
    "antigravity",
    "port",
    "local_token_file",
    "workspace_root",
    "node_key_file",
    "peer",
    "subscription_balances",
    "claude_balance_source",
    "enable_sdk",
    "harness_skip_permissions",
    "poll_s",
    "external_mcp_issuer_url",
    "external_mcp_allow_fake_ip_webhooks",
    "memory_search_uri",
    "deploy",
    "web_upstream_port",
)


def host_json_document(raw: bytes, *, home: Path) -> dict[str, object]:
    """The `host.json` object with its derived fields filled; unknown keys fail fast.

    A bootstrap holds only `HOST_BOOTSTRAP_FIELDS`. A full legacy file (one with `agents`) may also
    carry the registry fields, as import input until `host registry shrink` drops them.
    """
    # An older release's schedule keys read as absent; the host drops them on its first start.
    document = without_retired_node_config(_json_object(raw))
    full = "agents" in document
    for key in document:
        if key in HOST_BOOTSTRAP_FIELDS or (full and key in REGISTRY_FIELDS):
            continue
        if key in REGISTRY_FIELDS:
            raise ValueError(
                f"host.json key {key!r} is not a node bootstrap field: it lives in the Agent "
                "registry in state/host.db; edit it with `host registry export`, then `import`"
            )
        raise ValueError(
            f"host.json key {key!r} is not a node bootstrap field; data the running host writes "
            "lives in state/host.db or the Agent's agent.db (see host-registry.md)"
        )
    for key, value in derived_bootstrap(home).items():
        _ = document.setdefault(key, value)
    return document


def derived_bootstrap(home: Path) -> dict[str, object]:
    """Bootstrap fields with a convention: `host.json` names them only to differ from it."""
    return {
        "port": DEFAULT_HOST_PORT,
        "local_token_file": str(default_local_token_file(home)),
    }


def node_bootstrap(document: dict[str, object]) -> dict[str, object]:
    """The `host.json` fields that stay in the file once the registry lives in host.db."""
    return {key: value for key, value in document.items() if key not in REGISTRY_FIELDS}


def written_bootstrap(raw: bytes, *, home: Path) -> dict[str, object]:
    """The bootstrap `host registry shrink` writes: no registry field, no conventional value."""
    derived = derived_bootstrap(home)
    return {
        key: value
        for key, value in node_bootstrap(host_json_document(raw, home=home)).items()
        if key not in derived or _differs(value, derived[key])
    }


def _differs(value: object, derived: object) -> bool:
    if isinstance(value, str) and isinstance(derived, str):
        return Path(value).expanduser() != Path(derived)
    return value != derived


def is_full_host_json(raw: bytes) -> bool:
    return "agents" in _json_object(raw)


def _json_object(raw: bytes) -> dict[str, object]:
    return dict(_JSON_OBJECT.validate_json(raw))
