from datetime import UTC, datetime, timedelta
from pathlib import Path

from base.api_contracts.status import SubscriptionAccount
from base.lm.harness import RateLimitObserved
from services.agent_runner.agent_host.invocation.owner_runtime.peer.subscription_balances import (
    LocalSubscriptionBalances,
)


async def test_claude_receipt_retains_original_observation_age_and_drops_spend(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    account = SubscriptionAccount(provider="claude", account="fixture")
    unexpected = SubscriptionAccount(provider="claude", account="different")
    now = datetime(2026, 12, 14, 3, tzinfo=UTC)
    first = now
    store = LocalSubscriptionBalances(home, "mini", home.stat().st_uid, (account,), lambda: now)
    [empty] = store.read()
    assert not empty.windows and empty.observed_at is None
    await store.observe_claude(unexpected, RateLimitObserved("allowed", 0.5, None, "seven_day"))
    await store.observe_claude(account, RateLimitObserved("allowed", 0.5, None, "overage"))
    await store.observe_claude(account, RateLimitObserved("allowed", 1.3, None, "five_hour"))
    assert not (home / "subscription-balances").exists()

    reset = int((now + timedelta(hours=2)).timestamp())
    await store.observe_claude(account, RateLimitObserved("allowed_warning", 1, reset, "five_hour"))
    now += timedelta(minutes=5)
    await store.observe_claude(account, RateLimitObserved("allowed", 0.25, None, "seven_day"))
    [reading] = store.read()
    assert reading.observed_at == first and reading.expires_at == first + timedelta(minutes=30)
    assert [(window.name, window.remaining_percent) for window in reading.windows] == [
        ("session", 0),
        ("weekly", 75),
    ]
    assert reading.windows[0].resets_at == first + timedelta(hours=2)
    assert reading.windows[1].resets_at is None
    now += timedelta(minutes=26)
    await store.observe_claude(account, RateLimitObserved("allowed", 0.5, None, "seven_day"))
    [fresh] = store.read()
    assert fresh.observed_at == now
    assert [(window.name, window.remaining_percent) for window in fresh.windows] == [("weekly", 50)]
