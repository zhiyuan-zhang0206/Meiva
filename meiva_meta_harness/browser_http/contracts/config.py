"""Runtime-config API contract — the config-panel views the gateway serves and
the CLI reads/writes.

Downshifted from `gateway/schemas/config.py` so both sides of the wire can name
one type: the gateway registers these on `GET/PUT /api/config` (so they keep
their OpenAPI schema names `ConfigFieldWriteResult` / `ConfigWriteResult`), and `meiva config` thin clients
validate the response against them without importing up into `gateway`.
"""

from typing import Literal

from pydantic import (
    BaseModel,
)


class ResolvedFieldView(BaseModel):
    """One per-model-defaultable setting resolved for a specific model.

    The read-only mirror of `base/lm/registry.py:explain_setting`: the value an
    agent on this model boots with, plus every candidate layer and the name of
    the one that won. There is no write path here — an explicit value is edited
    as the normal config field of the same `name`, so the panel links back to
    that row rather than growing a second store.
    """

    name: str  # flat config field name — the same key GET/PUT /api/config uses
    label: str
    env_var: str
    description: str
    field_type: str  # "bool" | "string" | "int" | "float" | "enum"
    choices: list[str] | None = None
    group: str  # owning-domain label, e.g. "LLM", "Data plane"
    effective_value: object
    # Which layer produced effective_value. "explicit" = the user pinned it
    # (`.env` / exported env); the two defaults are code (registry.py).
    source: Literal["explicit", "model-default", "shared-default"]
    explicit_value: object  # None iff the user did not pin it
    model_default: object  # None iff this model has no per-model opinion
    shared_default: object  # the DEFAULT_TUNING floor; never None
    # Whether a spawn/restart config overlay may override this field per agent —
    # the one layer ABOVE `explicit` that this view cannot see (it is per
    # process, not per cluster).
    per_agent: bool
    restart_required: str


class ResolvedConfigView(BaseModel):
    """GET /api/config/resolved response — every tunable resolved for one model.

    `model` echoes the model actually resolved against (the cluster's own
    `llm_model` when the request omitted it). `registered` is False for a model
    id absent from the registry: resolution still works (it simply has no
    per-model layer, exactly as at runtime), and the flag lets the panel say so
    instead of presenting shared defaults as if the model had chosen them.
    """

    model: str
    registered: bool
    fields: list[ResolvedFieldView]


class ConfigFieldWriteResult(BaseModel):
    """Per-field verdict of a PUT /api/config write — `ok` plus a human-readable
    `reason` when the field was rejected (capability / scope / unknown).

    `reason` is None iff ok. The host-side op is authoritative for host-scope
    fields (re-validates remote_writable + capability); cluster fields can't
    fail a capability check, so they don't appear here on a self PUT.
    """

    ok: bool
    reason: str | None = None


class ConfigWriteResult(BaseModel):
    """PUT /api/config response — per-field results + whether anything was applied.

    `applied` is True iff every field passed and the write committed (atomic:
    one bad field -> nothing written for that owner). `restart_required` is the union of the
    written fields' restart targets ("agent" | "ops" | "gateway" | "all"), for
    the per-machine "needs restart" banner.
    """

    applied: bool
    results: dict[str, ConfigFieldWriteResult]
    restart_required: list[str]
