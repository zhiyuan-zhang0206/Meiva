import json
import stat
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

from base.api_contracts.host.status import (
    SubscriptionBalance,
    SubscriptionProvider,
    subscription_account_key,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.subscription_balances import (
    LocalSubscriptionBalances,
    parse_antigravity_auth_email,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity import (
    prepare_host_balances,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.host_status import (
    HostStatusService,
    PeerBalances,
)
from meiva_meta_harness.host.net.read_snapshot import PeerRead


def _local_balances(
    home: Path,
    node: str,
    aliases: Mapping[SubscriptionProvider, str],
    clock: Callable[[], datetime],
    *,
    antigravity: tuple[Path, Path],
) -> LocalSubscriptionBalances:
    database = prepare_host_balances(home, node, darwin=False)
    return LocalSubscriptionBalances(
        node,
        aliases,
        clock,
        database.local_host_balances,
        database.persist_balance,
        database.discard_prior_accounts,
        antigravity=antigravity,
        probe_log_dir=home / "run",
    )


def _peers(now: datetime, *balances: SubscriptionBalance) -> PeerRead[PeerBalances]:
    return PeerRead(
        {
            node: PeerBalances(
                node=node,
                observed_at=now,
                unavailable_hosts=(),
                entries=tuple(row for row in balances if row.node == node),
            )
            for node in {row.node for row in balances}
        },
        (),
    )


def _write_fake_antigravity_cli(
    path: Path,
    *,
    email_file: Path,
    count_file: Path | None = None,
    remaining_fraction: float = 0.75,
) -> Path:
    payload = json.dumps(
        {
            "status": "SUCCESS",
            "num_turns": 0,
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"window": "5h", "remaining_fraction": remaining_fraction},
                            ],
                        }
                    ]
                },
            },
        }
    )
    count_stmt = (
        f"Path({str(count_file)!r}).open('a', encoding='utf-8').write('x')"
        if count_file is not None
        else "pass"
    )
    script = (
        f"#!{sys.executable}\n"
        "from pathlib import Path\n"
        "import sys\n"
        f"email = Path({str(email_file)!r}).read_text(encoding='utf-8')\n"
        "log_path = None\n"
        "for i, arg in enumerate(sys.argv):\n"
        "    if arg == '--log-file' and i + 1 < len(sys.argv):\n"
        "        log_path = Path(sys.argv[i + 1])\n"
        "if log_path is not None and email:\n"
        "    _ = log_path.write_text(email, encoding='utf-8')\n"
        f"{count_stmt}\n"
        f"print({payload!r})\n"
    )
    _ = path.write_text(script, encoding="utf-8")
    path.chmod(stat.S_IRWXU)
    return path


def _agy_log_line(email: str) -> str:
    return (
        "I1222 02:08:37.129161       1 server_oauth.go:385] "
        f"applyAuthResult: email={email}, authMethod=consumer, quotaProject=\n"
    )


def test_parse_antigravity_auth_email_validates_and_picks_last_match() -> None:
    assert parse_antigravity_auth_email("") is None
    assert parse_antigravity_auth_email("applyAuthResult: email=, authMethod=consumer\n") is None
    assert parse_antigravity_auth_email("applyAuthResult: email=invalid, authMethod=x\n") is None
    assert parse_antigravity_auth_email("applyAuthResult: email=@example.com, x\n") is None
    assert parse_antigravity_auth_email("applyAuthResult: email=a@b@c, x\n") is None
    assert parse_antigravity_auth_email("applyAuthResult: email=\nuser@example.com\n") is None
    log = _agy_log_line("old@example.com") + _agy_log_line("Current@Example.COM")
    assert parse_antigravity_auth_email(log) == "Current@Example.COM"


async def test_antigravity_auth_id_collapses_four_hosts_and_overrides_stale_aliases(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 22, 2, 0, tzinfo=UTC)
    nodes = ("main-mini", "office-mini", "laptop-air", "office-air")
    email = "shared@example.com"
    expected = subscription_account_key(email, kind="email")
    readings: list[SubscriptionBalance] = []
    aliases_by_node: dict[str, dict[SubscriptionProvider, str]] = {
        "main-mini": {},
        "office-mini": {},
        "laptop-air": {"antigravity": "stale-alias-a"},
        "office-air": {"antigravity": "stale-alias-b"},
    }
    for idx, node in enumerate(nodes):
        host_home = tmp_path / node
        host_home.mkdir()
        email_file = host_home / "log.txt"
        _ = email_file.write_text(_agy_log_line(f"  {email.upper()}  " if idx == 2 else email))
        cli = _write_fake_antigravity_cli(host_home / "agy", email_file=email_file)
        sample_time = now - timedelta(minutes=idx)

        def _clock(t: datetime = sample_time) -> datetime:
            return t

        store = _local_balances(
            host_home,
            node,
            aliases_by_node[node],
            _clock,
            antigravity=(cli, host_home),
        )
        assert await store.refresh_antigravity_once()
        assert not (host_home / "run" / "agy-usage.log").exists()
        [reading] = store.read()
        assert reading.account == expected
        readings.append(reading)
        assert email not in reading.model_dump_json()

    status = HostStatusService(
        "main-mini",
        frozenset(nodes[1:]),
        lambda: now,
        None,
        lambda: (readings[0],),
    )
    merged = status._merge_balances((readings[0],), _peers(now, *readings[1:]))
    assert len(merged.entries) == 1
    assert merged.entries[0].node == "main-mini"
    assert merged.entries[0].account == expected

    later = now + timedelta(minutes=5)
    switched_email = "second@example.com"
    switched_key = subscription_account_key(switched_email, kind="email")
    air_home = tmp_path / "laptop-air"
    _ = (air_home / "log.txt").write_text(_agy_log_line(switched_email), encoding="utf-8")
    air_store = _local_balances(
        air_home,
        "laptop-air",
        {"antigravity": "stale-alias-a"},
        lambda: later,
        antigravity=(air_home / "agy", air_home),
    )
    assert await air_store.refresh_antigravity_once()
    [switched] = air_store.read()
    assert switched.account == switched_key
    assert switched_key != expected
    later_status = HostStatusService(
        "main-mini",
        frozenset(nodes[1:]),
        lambda: later,
        None,
        lambda: (readings[0],),
    )
    split = later_status._merge_balances((readings[0],), _peers(later, switched))
    assert {(row.node, row.account) for row in split.entries} == {
        ("main-mini", expected),
        ("laptop-air", switched_key),
    }


async def test_antigravity_deferral_reprobes_after_freshness_to_detect_local_switch(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 22, 3, 0, tzinfo=UTC)
    host_home = tmp_path / "air"
    host_home.mkdir()
    email_file = host_home / "log.txt"
    calls = host_home / "calls"
    first_email = "first@example.com"
    second_email = "second@example.com"
    first_key = subscription_account_key(first_email, kind="email")
    second_key = subscription_account_key(second_email, kind="email")
    _ = email_file.write_text(_agy_log_line(first_email), encoding="utf-8")
    cli = _write_fake_antigravity_cli(host_home / "agy", email_file=email_file, count_file=calls)
    store = _local_balances(
        host_home,
        "laptop-air",
        {"antigravity": "legacy-alias"},
        lambda: now,
        antigravity=(cli, host_home),
    )
    assert await store.refresh_antigravity_once()
    assert store.read()[0].account == first_key
    assert len(calls.read_text(encoding="utf-8")) == 1

    peer_seen: list[tuple[SubscriptionProvider, str]] = []

    async def preferred_has_first(provider: SubscriptionProvider, account: str) -> bool:
        peer_seen.append((provider, account))
        return provider == "antigravity" and account == first_key

    now += timedelta(minutes=10)
    assert not await store.refresh_antigravity_once(preferred_has_first)
    assert peer_seen == [("antigravity", first_key)]
    assert len(calls.read_text(encoding="utf-8")) == 1

    _ = email_file.write_text(_agy_log_line(second_email), encoding="utf-8")
    now += timedelta(minutes=20)
    assert await store.refresh_antigravity_once(preferred_has_first)
    assert len(calls.read_text(encoding="utf-8")) == 2
    assert store.read()[0].account == second_key
    assert (
        prepare_host_balances(host_home, "laptop-air", darwin=False)
        .local_host_balances()[0]
        .account
        == second_key
    )


async def test_antigravity_unreadable_or_missing_auth_log_fails_closed(tmp_path: Path) -> None:
    now = datetime(2026, 12, 22, 4, 0, tzinfo=UTC)
    host_home = tmp_path / "mini"
    host_home.mkdir()
    email_file = host_home / "log.txt"
    _ = email_file.write_text(_agy_log_line("user@example.com"), encoding="utf-8")
    cli = _write_fake_antigravity_cli(host_home / "agy", email_file=email_file)
    store = _local_balances(host_home, "main-mini", {}, lambda: now, antigravity=(cli, host_home))
    assert await store.refresh_antigravity_once()
    assert store.read()[0].account == subscription_account_key("user@example.com", kind="email")

    _ = email_file.write_text("corrupt log without email\n", encoding="utf-8")
    now += timedelta(minutes=5)
    assert await store.refresh_antigravity_once()
    [fallback] = store.read()
    assert fallback.account == subscription_account_key("main-mini", kind="host")

    _ = email_file.write_text("", encoding="utf-8")
    now += timedelta(minutes=5)
    aliased_store = _local_balances(
        host_home,
        "main-mini",
        {"antigravity": "fallback-alias"},
        lambda: now,
        antigravity=(cli, host_home),
    )
    assert await aliased_store.refresh_antigravity_once()
    assert aliased_store.read()[0].account == "fallback-alias"
    assert not (host_home / "run" / "agy-usage.log").exists()
