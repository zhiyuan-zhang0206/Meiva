# meiva:link docs/conventions/data/host-state-placement.md
"""The `host.json` node bootstrap: its closed key set and its derived fields.

`host.json` is only the node bootstrap. The Agent registry, its documents and every fact the
running host writes live in `state/host.db`; a legacy full `host.json` is not a configuration
shape.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from pydantic import BaseModel, TypeAdapter, ValidationError

from meiva_meta_harness.host.host_bootstrap import DEFAULT_HOST_PORT
from meiva_meta_harness.host_deploy.config import refused_fields

_JSON_OBJECT = TypeAdapter(dict[str, object])
# The node bootstrap: what must be known before host.db opens, what deploy tooling reads while the
# host is down, or what an older release reads on rollback. Nothing the host runs writes it.
HOST_BOOTSTRAP_FIELDS: Final[tuple[str, ...]] = (
    "node",
    "cluster",
    "meiva_harness_executable",
    "claude",
    "codex",
    "antigravity",
    "port",
    "credentials_file",
    "workspace_root",
    "peer",
    "subscription_account_aliases",
    "enable_sdk",
    "harness_skip_permissions",
    "poll_s",
    "write_pool_max_connections",
    "external_mcp_issuer_url",
    "external_mcp_allow_fake_ip_webhooks",
    "memory_search_uri",
    "deploy",
)


def host_json_document(raw: bytes, *, home: Path) -> dict[str, object]:
    """The `host.json` object with its derived fields filled; unknown keys fail fast.

    A bootstrap holds only `HOST_BOOTSTRAP_FIELDS`; every other key fails the load.
    """
    document = _json_object(raw, home / "host.json")
    for key in document:
        if key in HOST_BOOTSTRAP_FIELDS:
            continue
        raise ValueError(
            f"host.json key {key!r} is not a node bootstrap field; the Agent registry and data "
            "the running host writes live in state/host.db or the Agent's agent.db "
            "(see host-registry.md)"
        )
    for key, value in derived_bootstrap(home).items():
        _ = document.setdefault(key, value)
    return document


def derived_bootstrap(home: Path) -> dict[str, object]:
    """Bootstrap fields with a convention: `host.json` names them only to differ from it."""
    del home
    return {
        "port": DEFAULT_HOST_PORT,
    }


def _json_object(raw: bytes, path: Path) -> dict[str, object]:
    try:
        return dict(_JSON_OBJECT.validate_json(raw))
    except ValidationError as error:
        raise ValueError(f"{path} is not valid: {refused_fields(error)}") from None


def host_json_model[T: BaseModel](
    model: type[T], document: Mapping[str, object], *, path: Path
) -> T:
    """`document` as `model`. The error does not repeat a value, neither in its text nor as the cause
    that a traceback would print."""
    try:
        return model.model_validate_json(json.dumps(document))
    except ValidationError as error:
        raise ValueError(f"{path} is not valid: {refused_fields(error)}") from None
