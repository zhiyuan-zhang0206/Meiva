import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

from base.api_contracts.status import SubscriptionAccount, SubscriptionBalance
from base.cluster.authority.peer_contract.tests.signing import signed_membership, verify_document
from base.lm.harness import RateLimitObserved
from services.agent_runner.agent_host.invocation.owner_runtime.peer.owner_status import (
    LocalOwnerStatus,
)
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


async def test_antigravity_cli_probe_refreshes_and_replaces_expired_peer_placeholder(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve() / "home"
    home.mkdir(mode=0o700)
    agy_home = tmp_path.resolve() / "agy-home"
    agy_home.mkdir(mode=0o755)
    fake_agy = tmp_path.resolve() / "fake-agy"
    fake_agy.write_text(
        "#!/bin/sh\n"
        'printf \'{"status":"SUCCESS","num_turns":0,"command":{"name":"usage","data":{"groups":['
        '{"name":"Gemini Models","buckets":[{"window":"weekly","remaining_fraction":0.812,"reset_time":"2026-12-20T03:54:47Z"},'
        '{"window":"5h","remaining_fraction":0.78,"reset_time":"2026-12-14T14:55:02Z"}]},'
        '{"name":"Claude and GPT models","buckets":[{"window":"weekly","remaining_fraction":1.0,"reset_time":""},'
        '{"window":"5h","remaining_fraction":1.0,"reset_time":"1970-01-01T00:00:00Z"}]}'
        "]}}}\n'\n",
        encoding="utf-8",
    )
    fake_agy.chmod(stat.S_IRWXU)
    now = datetime(2026, 12, 14, 13, 55, tzinfo=UTC)
    store = LocalSubscriptionBalances(
        home,
        "macmini",
        home.stat().st_uid,
        (),
        lambda: now,
        antigravity=(fake_agy, agy_home),
    )
    [live] = store.read()
    assert live.provider == "antigravity" and live.account == "antigravity"
    assert [
        (w.group, w.name, round(w.remaining_percent, 1), w.resets_at is not None)
        for w in live.windows
    ] == [
        ("gemini", "weekly", 81.2, True),
        ("gemini", "session", 78.0, True),
        ("claude_gpt", "weekly", 100.0, False),
        ("claude_gpt", "session", 100.0, False),
    ]
    stale_mba = SubscriptionBalance(
        node="macbook-air",
        provider="antigravity",
        account="antigravity-388",
        observed_at=now - timedelta(hours=18),
        expires_at=now - timedelta(hours=17, minutes=30),
        windows=live.windows[:1],
    )
    trust = verify_document(signed_membership())
    status = LocalOwnerStatus("macmini", lambda: trust, lambda: now, None, lambda: (live,))
    merged = status._merge_balances(["macbook-air"], (live,), [(stale_mba,)])
    assert [(entry.node, entry.account, len(entry.windows)) for entry in merged.entries] == [
        ("macmini", "antigravity-388", 4)
    ]
