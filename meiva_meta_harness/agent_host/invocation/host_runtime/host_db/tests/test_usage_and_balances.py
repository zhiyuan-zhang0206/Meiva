from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.host.status import SubscriptionBalance, SubscriptionWindow
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import (
    ensure_host_db,
    host_db_connection,
    read_subscription_balances,
    record_attention_focus,
    summarize_host_attention,
    upsert_subscription_balance,
)
from meiva_meta_harness.domain.inbox.attention.host_store import read_host_focus_spans
from meiva_meta_harness.domain.inbox.attention.model import FocusEvent


def test_subscription_balances_are_local(tmp_path: Path) -> None:
    host_db = ensure_host_db(tmp_path / "state")
    now = datetime(2026, 12, 15, 18, tzinfo=UTC)
    local = SubscriptionBalance(
        node="mini",
        provider="codex",
        account="local",
        observed_at=now,
        expires_at=now + timedelta(minutes=30),
        windows=(SubscriptionWindow(name="primary", remaining_percent=72.5),),
    )
    remote = local.model_copy(update={"node": "air"})
    with host_db_connection(host_db) as conn:
        with pytest.raises(ValueError, match="another Host"):
            _ = upsert_subscription_balance(conn, remote, local_host="mini")
        assert upsert_subscription_balance(conn, local, local_host="mini")
        assert read_subscription_balances(conn, source_host="mini") == (local,)
        assert read_subscription_balances(conn, source_host="air") == ()


def test_subscription_balance_precision_lww(tmp_path: Path) -> None:
    db_mini = ensure_host_db(tmp_path / "mini" / "state")
    now = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)
    exact_s = SubscriptionBalance(
        node="main-mini",
        provider="codex",
        account="codex-52",
        observed_at=now,
        expires_at=now + timedelta(minutes=30),
        windows=(SubscriptionWindow(group="default", name="primary", remaining_percent=80.0),),
    )
    subsec = SubscriptionBalance(
        node="main-mini",
        provider="codex",
        account="codex-52",
        observed_at=now + timedelta(microseconds=500_000),
        expires_at=now + timedelta(minutes=30),
        windows=(SubscriptionWindow(group="default", name="primary", remaining_percent=79.0),),
    )
    with host_db_connection(db_mini) as conn_mini:
        assert upsert_subscription_balance(conn_mini, exact_s, local_host="main-mini")
        assert upsert_subscription_balance(conn_mini, subsec, local_host="main-mini")
        assert not upsert_subscription_balance(conn_mini, exact_s, local_host="main-mini")
        by_key = {
            (b.provider, b.account): b
            for b in read_subscription_balances(conn_mini, source_host="main-mini")
        }
        assert by_key[("codex", "codex-52")].node == "main-mini"


def test_attention_merges_current_local_evidence_across_hosts(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 16, 1, tzinfo=UTC)
    since = t0 - timedelta(minutes=5)
    until = t0 + timedelta(minutes=10)
    events: list[FocusEvent] = []
    first, second = (UUID(f"0190a000-0000-7000-8000-00000000000{n}") for n in (1, 2))
    for node, agent, offset in (("mini", first, 0), ("air", second, 2)):
        db = ensure_host_db(tmp_path / node / "state")
        with host_db_connection(db) as conn:
            record_attention_focus(
                conn,
                host=node,
                client_id="tab-1",
                agent_uuid=agent,
                at=t0 + timedelta(minutes=offset),
                span_id=f"span-{agent}",
            )
            assert read_host_focus_spans(conn, host="unknown", since=since, until=until) == ()
            events.extend(
                event
                for span in read_host_focus_spans(conn, host=node, since=since, until=until)
                for event in span.events()
            )
    assert [(event.client_id, event.agent_uuid) for event in events] == [
        ("tab-1", first),
        ("tab-1", second),
    ]
    for zone, expected in ((None, None), ("Europe/London", 480.0), ("Asia/Shanghai", 0.0)):
        summary = summarize_host_attention(
            events, (), since=since, until=until, default_timezone=zone
        )
        assert summary.quiet_seconds == expected
        assert summary.switches == 1
