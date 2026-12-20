# meiva:link meiva_harness/lm/usage/README.md
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class UsageLedgerEntry:
    call_id: str
    occurred_at: datetime
    agent_id: int | None
    machine: str
    cluster: str
    source: str | None
    billing: str
    usage_kind: str
    model: str
    requested_model: str | None
    provider: str | None
    provider_request_id: str | None
    calls: int
    complete: bool
    tokens_in: int | None
    tokens_out: int | None
    tokens_reasoning: int | None
    cache_read: int | None
    cache_write_5m: int | None
    cache_write_1h: int | None
    cache_write_30m: int | None
    cost_usd: Decimal | None
    price_snapshot: dict[str, float | str]
    price_source: str | None


class UsageLedgerWriteError(RuntimeError):
    pass


class UsageLedgerConflictError(UsageLedgerWriteError):
    pass


@dataclass(frozen=True, slots=True)
class UsageLedger:
    write_usage_row: Callable[[UsageLedgerEntry], bool]
    machine: Callable[[], str]
    cluster: str
    new_call_id: Callable[[], str]


def provider_request_id(metadata: Mapping[str, object]) -> str | None:
    for field in ("request_id", "id"):
        receipt = metadata.get(field)
        if isinstance(receipt, str) and receipt:
            return receipt
    return None


def provider_call_id(provider: str, request_id: str) -> str:
    return f"api:provider:{provider}:{request_id}"
