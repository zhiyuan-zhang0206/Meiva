import asyncio
import stat
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from base.api_contracts.status import (
    LiveSubscriptionBalances,
    SubscriptionAccount,
    SubscriptionBalance,
    SubscriptionWindow,
)
from base.cluster.authority.peer_contract.tests.signing import signed_membership, verify_document
from base.cluster.authority.peer_contract.trust import ClusterTrust
from base.lm.harness import RateLimitObserved
from services.agent_runner.agent_host.invocation.owner_runtime.peer.owner_status import (
    LiveOwnerStatusPeer,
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
    assert store.read() == ()
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as group:
        _ = group.create_task(store.refresh_loop(stop))
        deadline = time.monotonic() + 3.0
        rows: tuple[SubscriptionBalance, ...] = ()
        while time.monotonic() < deadline:
            rows = store.read()
            if rows:
                break
            await asyncio.sleep(0.02)
        stop.set()
    assert len(rows) == 1
    live = rows[0]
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
    assert merged.unavailable_nodes == ()


async def _wait_until(predicate: Callable[[], bool], timeout_s: float = 3.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)


async def test_local_read_is_non_blocking_while_antigravity_probe_runs(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve() / "home"
    home.mkdir(mode=0o700)
    agy_home = tmp_path.resolve() / "agy-home"
    agy_home.mkdir(mode=0o755)
    started = tmp_path.resolve() / "started"
    release = tmp_path.resolve() / "release"
    count_file = tmp_path.resolve() / "calls"
    fake_agy = tmp_path.resolve() / "fake-agy-slow"
    _ = fake_agy.write_text(
        "#!/bin/sh\n"
        f'printf "x" >> "{count_file}"\n'
        f'touch "{started}"\n'
        f'while [ ! -f "{release}" ]; do sleep 0.02; done\n'
        'printf \'{"status":"SUCCESS","num_turns":0,"command":{"name":"usage","data":{"groups":['
        '{"name":"Gemini Models","buckets":[{"window":"5h","remaining_fraction":0.88,"reset_time":"2026-12-14T18:00:00Z"}]}'
        "]}}}\n'\n",
        encoding="utf-8",
    )
    fake_agy.chmod(stat.S_IRWXU)
    now = datetime(2026, 12, 14, 14, 0, tzinfo=UTC)
    store = LocalSubscriptionBalances(
        home,
        "macmini",
        home.stat().st_uid,
        (),
        lambda: now,
        antigravity=(fake_agy, agy_home),
    )
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as group:
        _ = group.create_task(store.refresh_loop(stop))
        await _wait_until(started.exists, timeout_s=2.0)
        assert started.exists()

        t0 = time.monotonic()
        assert store.read() == ()
        assert time.monotonic() - t0 < 0.02

        t1 = time.monotonic()
        assert store.read() == ()
        assert time.monotonic() - t1 < 0.02
        assert len(count_file.read_text(encoding="utf-8")) == 1

        _ = release.write_text("go", encoding="utf-8")
        await _wait_until(lambda: bool(store.read()), timeout_s=3.0)
        rows = store.read()
        stop.set()
    assert len(rows) == 1
    live = rows[0]
    assert live.provider == "antigravity"
    assert live.windows[0].remaining_percent == 88.0
    assert (home / "subscription-balances" / "antigravity-antigravity.json").is_file()


def test_single_source_merge_picks_freshest_and_hides_unavailable_when_satisfied() -> None:
    now = datetime(2026, 12, 14, 14, 0, tzinfo=UTC)
    trust = verify_document(signed_membership())
    older_codex = SubscriptionBalance(
        node="macmini",
        provider="codex",
        account="managed",
        observed_at=now - timedelta(minutes=5),
        expires_at=now + timedelta(minutes=25),
        windows=(
            SubscriptionWindow(
                name="primary",
                duration_minutes=300,
                remaining_percent=60.0,
                resets_at=now + timedelta(hours=2),
            ),
        ),
    )
    fresher_codex = SubscriptionBalance(
        node="company-air",
        provider="codex",
        account="managed",
        observed_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(minutes=29),
        windows=(
            SubscriptionWindow(
                name="primary",
                duration_minutes=300,
                remaining_percent=55.0,
                resets_at=now + timedelta(hours=2),
            ),
        ),
    )
    status = LocalOwnerStatus("macmini", lambda: trust, lambda: now, None, lambda: (older_codex,))
    merged = status._merge_balances(
        ["company-air", "company-mini"],
        (older_codex,),
        [(fresher_codex,), None],
        failed=frozenset({"company-mini"}),
    )
    assert [(entry.node, entry.provider, entry.windows[0].remaining_percent) for entry in merged.entries] == [
        ("company-air", "codex", 55.0)
    ]
    assert merged.unavailable_nodes == ()

    missing_claude = SubscriptionBalance(node="macmini", provider="claude", account="managed")
    incomplete = status._merge_balances(
        ["company-mini"],
        (older_codex, missing_claude),
        [None],
        failed=frozenset({"company-mini"}),
    )
    assert incomplete.unavailable_nodes == ("company-mini",)


async def test_read_balances_is_instant_when_peer_hangs_and_uses_background_cache() -> None:
    now = datetime(2026, 12, 14, 14, 0, tzinfo=UTC)
    trust = verify_document(signed_membership())
    local_codex = SubscriptionBalance(
        node="mini",
        provider="codex",
        account="managed",
        observed_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(minutes=29),
        windows=(
            SubscriptionWindow(
                name="primary",
                duration_minutes=300,
                remaining_percent=92.0,
                resets_at=now + timedelta(hours=3),
            ),
        ),
    )
    peer_claude = SubscriptionBalance(
        node="air",
        provider="claude",
        account="managed",
        observed_at=now - timedelta(minutes=2),
        expires_at=now + timedelta(minutes=28),
        windows=(
            SubscriptionWindow(
                name="session",
                duration_minutes=300,
                remaining_percent=80.0,
                resets_at=now + timedelta(hours=3),
            ),
        ),
    )
    release_hang = asyncio.Event()
    calls: list[str] = []

    class _FakePeer:
        async def balances(
            self, node: str, _trust: ClusterTrust
        ) -> tuple[SubscriptionBalance, ...] | None:
            calls.append(node)
            if node == "mba":
                _ = await release_hang.wait()
                return None
            if node == "air":
                return (peer_claude,)
            return ()

    status = LocalOwnerStatus(
        "mini",
        lambda: trust,
        lambda: now,
        cast("LiveOwnerStatusPeer", _FakePeer()),
        lambda: (local_codex,),
    )
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as group:
        _ = group.create_task(status.sync_loop(stop))
        deadline = time.monotonic() + 1.0
        while "air" not in status._peer_cache.entries and time.monotonic() < deadline:
            await asyncio.sleep(0.01)

        t0 = time.monotonic()
        code, body, _ = await status.read_balances(b"{}")
        elapsed = time.monotonic() - t0
        assert code == 200
        assert elapsed < 0.05
        first = LiveSubscriptionBalances.model_validate_json(body)
        assert [(e.provider, e.node) for e in first.entries] == [
            ("claude", "air"),
            ("codex", "mini"),
        ]
        assert first.unavailable_nodes == ()

        release_hang.set()
        stop.set()

    t1 = time.monotonic()
    code2, body2, _ = await status.read_balances(b"{}")
    elapsed2 = time.monotonic() - t1
    assert code2 == 200
    assert elapsed2 < 0.05
    second = LiveSubscriptionBalances.model_validate_json(body2)
    assert [(e.provider, e.node) for e in second.entries] == [
        ("claude", "air"),
        ("codex", "mini"),
    ]
    assert second.unavailable_nodes == ()
    assert calls.count("air") == 1
