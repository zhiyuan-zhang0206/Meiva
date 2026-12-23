import asyncio
import json
import stat
import sys
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from textwrap import dedent
from uuid import UUID

import httpx

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.status import (
    LiveSubscriptionBalances,
    SubscriptionBalance,
    SubscriptionProvider,
    SubscriptionWindow,
    subscription_account_key,
)
from base.lm.harness import RateLimitObserved
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    read_config,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.subscription_balances import (
    LocalSubscriptionBalances,
    parse_antigravity_usage_json,
    parse_codex_rate_limits_json,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity import (
    prepare_host_balances,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provider_settings import (
    InputSettings,
    harness_config,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.host_status import (
    HostStatusService,
    PeerBalances,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.status_contracts import (
    HostStatusAck,
)
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    birth_fixture,
)
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.host_status import HostStatusPeer
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply
from meiva_meta_harness.host.net.read_snapshot import SNAPSHOT_TIMEOUT_S, PeerRead


def _local_balances(
    home: Path,
    node: str,
    aliases: Mapping[SubscriptionProvider, str],
    clock: Callable[[], datetime],
    *,
    antigravity: tuple[Path, Path] | None = None,
    codex: tuple[Path, Path] | None = None,
    claude: tuple[Path, Path] | None = None,
    environ: Mapping[str, str] | None = None,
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
        codex=codex,
        claude=claude,
        probe_log_dir=home / "run",
        environ={} if environ is None else environ,
    )


async def test_claude_balance_retains_original_observation_age_and_drops_spend(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    now = datetime(2026, 12, 14, 3, tzinfo=UTC)
    first = now
    store = _local_balances(home, "mini", {"claude": "fixture"}, lambda: now)
    [empty] = store.read()
    assert not empty.windows and empty.observed_at is None
    await store.observe_claude(RateLimitObserved("allowed", 0.5, None, "overage"))
    await store.observe_claude(RateLimitObserved("allowed", 1.3, None, "five_hour"))
    assert prepare_host_balances(home, "mini", darwin=False).local_host_balances() == ()

    reset = int((now + timedelta(hours=2)).timestamp())
    await store.observe_claude(RateLimitObserved("allowed_warning", 1, reset, "five_hour"))
    now += timedelta(minutes=5)
    await store.observe_claude(RateLimitObserved("allowed", 0.25, None, "seven_day"))
    [reading] = store.read()
    assert reading.observed_at == first and reading.expires_at == first + timedelta(minutes=30)
    assert [(window.name, window.remaining_percent) for window in reading.windows] == [
        ("session", 0),
        ("weekly", 75),
    ]
    assert reading.windows[0].resets_at == first + timedelta(hours=2)
    assert reading.windows[1].resets_at is None
    now += timedelta(minutes=26)
    await store.observe_claude(RateLimitObserved("allowed", 0.5, None, "seven_day"))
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
    _ = fake_agy.write_text(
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
    store = _local_balances(
        home,
        "main-mini",
        {},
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
    assert live.provider == "antigravity"
    assert live.account == subscription_account_key("main-mini", kind="host")
    assert [
        (w.group, w.name, round(w.remaining_percent, 1), w.resets_at is not None)
        for w in live.windows
    ] == [
        ("gemini", "weekly", 81.2, True),
        ("gemini", "session", 78.0, True),
        ("claude_gpt", "weekly", 100.0, False),
        ("claude_gpt", "session", 100.0, False),
    ]
    stale_laptop = SubscriptionBalance(
        node="laptop-air",
        provider="antigravity",
        account="antigravity-388",
        observed_at=now - timedelta(hours=18),
        expires_at=now - timedelta(hours=17, minutes=30),
        windows=live.windows[:1],
    )
    status = HostStatusService(
        "main-mini", frozenset({"mini", "air", "laptop-air"}), lambda: now, None, lambda: (live,)
    )
    merged = status._merge_balances((live,), _peers(now, stale_laptop))
    assert merged.entries == (stale_laptop, live)
    assert merged.unavailable_hosts == ()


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
    store = _local_balances(
        home,
        "main-mini",
        {},
        lambda: now,
        antigravity=(fake_agy, agy_home),
    )
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as group:
        _ = group.create_task(store.refresh_loop(stop))
        await _wait_until(started.exists, timeout_s=2.0)
        assert started.exists()

        assert store.read() == ()
        assert not release.exists()

        assert store.read() == ()
        assert not release.exists()
        assert len(count_file.read_text(encoding="utf-8")) == 1

        _ = release.write_text("go", encoding="utf-8")
        await _wait_until(lambda: bool(store.read()), timeout_s=3.0)
        rows = store.read()
        stop.set()
    assert len(rows) == 1
    live = rows[0]
    assert live.provider == "antigravity"
    assert live.windows[0].remaining_percent == 88.0
    assert not (home / "subscription-balances").exists()


async def test_antigravity_launcher_parser_accepts_the_balance_probe_argv(tmp_path: Path) -> None:
    home = tmp_path.resolve() / "home"
    home.mkdir(mode=0o700)
    agy_home = tmp_path.resolve() / "agy-home"
    agy_home.mkdir(mode=0o755)
    fixture = Path(__file__).parents[4] / "agent_host/invocation/provider/tests/host_agy_cli.py"
    executable = tmp_path.resolve() / "agy"
    _ = executable.write_text(f"#!{sys.executable}\n{fixture.read_text(encoding='utf-8')}")
    executable.chmod(stat.S_IRWXU)
    now = datetime(2026, 12, 14, 13, 55, tzinfo=UTC)
    store = _local_balances(
        home,
        "main-mini",
        {},
        lambda: now,
        antigravity=(executable, agy_home),
    )
    assert await store.refresh_antigravity_once() is True
    [reading] = store.read()
    assert [(window.group, window.name) for window in reading.windows] == [
        ("gemini", "session"),
        ("gemini", "weekly"),
        ("claude_gpt", "session"),
        ("claude_gpt", "weekly"),
    ]


def _peers(
    now: datetime, *balances: SubscriptionBalance, unavailable: tuple[str, ...] = ()
) -> PeerRead[PeerBalances]:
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
        unavailable,
    )


def test_merge_picks_freshest_and_preserves_unavailable_hosts() -> None:
    now = datetime(2026, 12, 14, 14, 0, tzinfo=UTC)
    older_codex = SubscriptionBalance(
        node="main-mini",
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
        node="office-air",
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
    ended_codex = fresher_codex.model_copy(
        update={
            "node": "laptop-air",
            "observed_at": now,
            "windows": (fresher_codex.windows[0].model_copy(update={"resets_at": now}),),
        }
    )
    status = HostStatusService(
        "main-mini",
        frozenset({"mini", "air", "laptop-air"}),
        lambda: now,
        None,
        lambda: (older_codex,),
    )
    merged = status._merge_balances(
        (older_codex,), _peers(now, fresher_codex, ended_codex, unavailable=("office-mini",))
    )
    assert merged.entries == (fresher_codex,)
    assert merged.unavailable_hosts == ("office-mini",)


async def test_read_balances_has_one_deadline_and_drops_unreachable_peer_data() -> None:
    now = datetime(2026, 12, 14, 14, 0, tzinfo=UTC)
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
    blocked = asyncio.Event()
    air_online = True

    async def transport(request: httpx.Request) -> httpx.Response:
        if request.url.host == "laptop-air":
            _ = await blocked.wait()
        if request.url.host == "air" and air_online:
            return httpx.Response(
                200, content=_peers(now, peer_claude).replies["air"].model_dump_json()
            )
        return httpx.Response(503)

    nodes = frozenset({"air", "laptop-air"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        exchange = AgentMessagePeerExchange(http, lambda node: httpx.URL(f"http://{node}"))
        status = HostStatusService(
            "mini",
            nodes,
            lambda: now,
            HostStatusPeer("mini", nodes, exchange, lambda: now),
            lambda: (local_codex,),
        )
        async with asyncio.timeout(SNAPSHOT_TIMEOUT_S + 1.0):
            code, body, _ = await status.read_balances()
        assert code == 200
        first = LiveSubscriptionBalances.model_validate_json(body)
        assert first.entries == (peer_claude, local_codex)
        assert first.unavailable_hosts == ("laptop-air",)
        air_online = False
        blocked.set()
        code, body, _ = await status.read_balances()
        assert code == 200
        second = LiveSubscriptionBalances.model_validate_json(body)
        assert second.entries == (local_codex,)
        assert second.unavailable_hosts == ("air", "laptop-air")


def test_expired_host_only_balance_keeps_its_own_account() -> None:
    now = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)
    synthetic = SubscriptionBalance(
        node="main-mini",
        provider="antigravity",
        account="host-0051be041881b11796da2d01dbd15a91",
        observed_at=now - timedelta(hours=2),
        expires_at=now - timedelta(hours=1, minutes=30),
        windows=(
            SubscriptionWindow(
                group="gemini", name="session", duration_minutes=300, remaining_percent=70.0
            ),
        ),
    )
    much_older_air = SubscriptionBalance(
        node="laptop-air",
        provider="antigravity",
        account="antigravity-388",
        observed_at=now - timedelta(hours=48),
        expires_at=now - timedelta(hours=47, minutes=30),
        windows=(
            SubscriptionWindow(
                group="gemini", name="session", duration_minutes=300, remaining_percent=95.89
            ),
        ),
    )
    status = HostStatusService(
        "main-mini",
        frozenset({"mini", "air", "laptop-air"}),
        lambda: now,
        None,
    )
    merged = status._merge_balances((synthetic,), _peers(now, much_older_air))
    assert merged.entries == (much_older_air, synthetic)


def _fake_codex(root: Path) -> tuple[Path, Path, Path]:
    replies = root / "codex-replies.json"
    calls = root / "codex-calls.txt"
    executable = root / "codex"
    _ = executable.write_text(
        f"#!{sys.executable}\n"
        + dedent(
            """
            import json, os, sys
            from pathlib import Path

            assert "CODEX_HOME" not in os.environ
            assert sys.argv[1:] == ["app-server"]
            home = Path(os.environ["HOME"])
            replies = home / "codex-replies.json"
            calls = home / "codex-calls.txt"
            for line in sys.stdin:
                call = json.loads(line)
                method = call["method"]
                with calls.open("a") as log:
                    print(method, file=log)
                if method == "initialized":
                    continue
                if method == "account/read":
                    assert call["params"] == {"refreshToken": False}
                if method == "account/rateLimits/read":
                    assert call.get("params") is None
                result = json.loads(replies.read_text()).get(method, {"result": {}})
                print(json.dumps({"id": call["id"], **result}), flush=True)
            """
        ),
        encoding="utf-8",
    )
    executable.chmod(stat.S_IRWXU)
    return executable, replies, calls


def _codex_replies(
    path: Path,
    *,
    user_id: str | None = None,
    email: str | None = None,
    signed_out: bool = False,
    rpc_error: bool = False,
) -> None:
    account = None if signed_out else {"type": "chatgpt", "email": email}
    rates = (
        {"error": {"code": -32603, "message": "upstream failure"}}
        if rpc_error
        else {
            "result": {
                "rateLimits": {
                    "primary": {"usedPercent": 22, "windowDurationMins": 300, "resetsAt": 1e100}
                }
            }
        }
    )
    _ = path.write_text(
        json.dumps(
            {
                "account/read": {
                    "result": {
                        "requiresOpenaiAuth": True,
                        "account": account,
                        "userId": user_id,
                        "workspaceRouting": {"chatgptAccountId": "shared-workspace"},
                    }
                },
                "account/rateLimits/read": rates,
            }
        ),
        encoding="utf-8",
    )


async def test_codex_account_switch_clears_old_sample_before_deferring_probe(
    tmp_path: Path,
) -> None:
    executable, replies, calls = _fake_codex(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    now = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)
    aliases: dict[SubscriptionProvider, str] = {"codex": "explicit-alias"}
    launch = executable, tmp_path
    store = _local_balances(home, "mini", aliases, lambda: now, codex=launch)
    assert store.read() == ()

    _codex_replies(replies, user_id="user-one", email="first@example.com")
    assert await store.refresh_codex_once()
    [sample] = store.read()
    assert sample.account == subscription_account_key("user-one", kind="user")
    assert (sample.windows[0].remaining_percent, sample.windows[0].resets_at) == (78.0, None)
    assert calls.read_text().splitlines() == [
        "initialize",
        "initialized",
        "account/read",
        "account/rateLimits/read",
    ]
    restarted = _local_balances(home, "mini", aliases, lambda: now, codex=launch)
    assert restarted.read() == (sample,)

    async def peer_has_sample(provider: SubscriptionProvider, account: str) -> bool:
        assert provider == "codex"
        assert account == subscription_account_key("user-two", kind="user")
        assert restarted.read() == ()
        return True

    _codex_replies(replies, user_id="user-two", email="first@example.com")
    assert not await restarted.refresh_codex_once(peer_has_sample)
    assert "account/rateLimits/read" not in calls.read_text().splitlines()[4:]
    assert prepare_host_balances(home, "mini", darwin=False).local_host_balances() == ()
    assert await restarted.refresh_codex_once()
    _codex_replies(replies, signed_out=True)
    assert not await restarted.refresh_codex_once()
    assert restarted.read() == ()


async def test_codex_rpc_error_retains_sample_and_cools_down_the_probe(tmp_path: Path) -> None:
    executable, replies, calls = _fake_codex(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    now = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)
    store = _local_balances(home, "mini", {}, lambda: now, codex=(executable, tmp_path))
    _codex_replies(replies, email=" First@Example.com ")
    assert await store.refresh_codex_once()
    [sample] = store.read()
    assert sample.account == subscription_account_key("first@example.com", kind="email")

    now += timedelta(minutes=5)
    _codex_replies(replies, email="first@example.com", rpc_error=True)
    assert not await store.refresh_codex_once()
    assert store.read() == (sample,)
    first_failure = calls.read_text()
    now += timedelta(minutes=1)
    assert not await store.refresh_codex_once()
    assert calls.read_text() == first_failure
    now += timedelta(minutes=4)
    _codex_replies(replies, email="first@example.com")
    assert await store.refresh_codex_once()
    assert store.read()[0].observed_at == now


def test_provider_windows_keep_passed_reset_times() -> None:
    reset = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)
    [codex] = parse_codex_rate_limits_json(
        {"rateLimits": {"primary": {"usedPercent": 22, "resetsAt": reset.timestamp()}}}
    )
    [agy] = parse_antigravity_usage_json(
        json.dumps(
            {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "window": "5h",
                                        "remaining_fraction": 0.8,
                                        "reset_time": reset.isoformat(),
                                    }
                                ],
                            }
                        ]
                    },
                },
            }
        )
    )
    assert codex.resets_at == agy.resets_at == reset


async def test_antigravity_probe_logs_warnings_and_passes_launchd_env(
    tmp_path: Path,
) -> None:
    from base.log import logger
    from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.subscription_balances import (
        ANTIGRAVITY_CLI_TIMEOUT_S,
    )

    assert ANTIGRAVITY_CLI_TIMEOUT_S >= 15.0
    home = tmp_path.resolve() / "home"
    home.mkdir(mode=0o700)
    agy_home = tmp_path.resolve() / "agy-home"
    agy_home.mkdir(mode=0o755)
    bin_dir = tmp_path.resolve() / "custom-bin"
    bin_dir.mkdir(mode=0o755)
    custom_tmp = str(tmp_path.resolve() / "custom-tmp")
    env_dump = tmp_path.resolve() / "env.txt"
    fake_agy = bin_dir / "agy"
    _ = fake_agy.write_text(
        "#!/bin/sh\n"
        f'printf "%s|%s|%s|%s" "$HOME" "$PATH" "$TMPDIR" "$LANG" > "{env_dump}"\n'
        'echo "auth expired" >&2\n'
        "exit 1\n",
        encoding="utf-8",
    )
    fake_agy.chmod(stat.S_IRWXU)
    now = datetime(2026, 12, 16, 1, 0, tzinfo=UTC)
    store = _local_balances(
        home,
        "main-mini",
        {},
        lambda: now,
        antigravity=(fake_agy, agy_home),
        environ={"PATH": "/usr/bin:/bin", "TMPDIR": custom_tmp, "LANG": "en_US.UTF-8"},
    )
    messages: list[str] = []
    sink_id = logger.add(lambda msg: messages.append(str(msg)), level="WARNING")
    try:
        assert await store.refresh_antigravity_once() is False
    finally:
        logger.remove(sink_id)
    assert any("Antigravity balance probe exited with status 1" in entry for entry in messages)
    captured = env_dump.read_text(encoding="utf-8").split("|")
    assert captured[0] == str(agy_home)
    assert "/usr/bin:/bin" in captured[1]
    assert str(agy_home / ".local" / "bin") in captured[1]
    assert captured[2] == custom_tmp
    assert captured[3] == "en_US.UTF-8"

    past_reset = SubscriptionBalance(
        node="main-mini",
        provider="antigravity",
        account=subscription_account_key("main-mini", kind="host"),
        observed_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(minutes=29),
        windows=(
            SubscriptionWindow(
                group="gemini",
                name="session",
                remaining_percent=40.0,
                resets_at=now - timedelta(seconds=1),
            ),
        ),
    )
    assert store.persist(past_reset)
    _ = fake_agy.write_text(
        "#!/bin/sh\n"
        'printf \'{"status":"SUCCESS","num_turns":0,"command":{"name":"usage","data":{"groups":['
        '{"name":"Gemini Models","buckets":[{"window":"5h","remaining_fraction":0.95,"reset_time":"2026-12-16T06:00:00Z"}]}'
        "]}}}\n'\n",
        encoding="utf-8",
    )
    store_after_cooldown = _local_balances(
        home,
        "main-mini",
        {},
        lambda: now,
        antigravity=(fake_agy, agy_home),
    )
    assert await store_after_cooldown.refresh_antigravity_once() is True
    [refreshed] = store_after_cooldown.read()
    assert refreshed.windows[0].remaining_percent == 95.0


async def test_unknown_provider_identities_are_scoped_to_the_host(tmp_path: Path) -> None:
    executable, replies, _calls = _fake_codex(tmp_path)
    _codex_replies(replies)
    now = datetime(2026, 12, 16, 2, 0, tzinfo=UTC)
    accounts: list[str] = []
    for node in ("mini", "air"):
        home = tmp_path / node
        home.mkdir()
        store = _local_balances(home, node, {}, lambda: now, codex=(executable, tmp_path))
        assert await store.refresh_codex_once()
        rows = store.read()
        assert len(rows) == 1
        accounts.append(rows[0].account)
    assert accounts == [subscription_account_key(node, kind="host") for node in ("mini", "air")]
    assert accounts[0] != accounts[1]


async def test_any_local_claude_agent_can_supply_observations(tmp_path: Path) -> None:
    request, agent = birth_fixture(tmp_path)
    config = read_config(request.config, home=request.home)
    now = datetime(2026, 12, 16, 2, 0, tzinfo=UTC)
    store = _local_balances(request.home, config.node, {"claude": "fallback"}, lambda: now)
    account = subscription_account_key("first@example.com", kind="email")
    other = agent.model_copy(update={"agent": UUID("0190a000-0000-7000-8000-000000000099")})
    for entry, window in ((agent, "five_hour"), (other, "seven_day")):
        harness_cfg = harness_config(
            config,
            request.home,
            entry,
            {"HOME": str(tmp_path)},
            user_home=tmp_path,
            meiva_home=tmp_path,
            balances=store,
            input_settings=InputSettings(None, 0),
        )
        assert harness_cfg.harness is Harness.CLAUDE_CODE
        assert harness_cfg.observe_claude_rate_limit is not None
        await harness_cfg.observe_claude_rate_limit(
            RateLimitObserved("allowed", 0.2, None, window, account_key=account)
        )

    [observed] = prepare_host_balances(
        request.home, config.node, darwin=False
    ).local_host_balances()
    assert observed.account == account
    assert {window.name for window in observed.windows} == {"session", "weekly"}
    switched = subscription_account_key("second@example.com", kind="email")
    await store.observe_claude(
        RateLimitObserved("allowed", 0.5, None, "seven_day", account_key=switched)
    )
    [observed] = prepare_host_balances(
        request.home, config.node, darwin=False
    ).local_host_balances()
    assert observed.account == switched
    assert [(window.name, window.remaining_percent) for window in observed.windows] == [
        ("weekly", 50.0)
    ]


async def test_read_balances_merges_three_models_across_any_host() -> None:
    now = datetime(2026, 12, 16, 3, 0, tzinfo=UTC)
    local_codex = SubscriptionBalance(
        node="mini",
        provider="codex",
        account="codex",
        observed_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(minutes=29),
        windows=(SubscriptionWindow(name="primary", duration_minutes=300, remaining_percent=91.0),),
    )
    peer_claude = SubscriptionBalance(
        node="air",
        provider="claude",
        account="claude",
        observed_at=now - timedelta(minutes=2),
        expires_at=now + timedelta(minutes=28),
        windows=(SubscriptionWindow(name="session", duration_minutes=300, remaining_percent=65.0),),
    )
    peer_agy = SubscriptionBalance(
        node="laptop-air",
        provider="antigravity",
        account="antigravity-388",
        observed_at=now - timedelta(minutes=3),
        expires_at=now + timedelta(minutes=27),
        windows=(
            SubscriptionWindow(
                group="gemini", name="session", duration_minutes=300, remaining_percent=84.0
            ),
        ),
    )

    nodes = frozenset({"air", "laptop-air"})
    replies = _peers(now, peer_claude, peer_agy).replies

    def transport(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=replies[request.url.host].model_dump_json())

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        exchange = AgentMessagePeerExchange(http, lambda node: httpx.URL(f"http://{node}"))
        status = HostStatusService(
            "mini",
            nodes,
            lambda: now,
            HostStatusPeer("mini", nodes, exchange, lambda: now),
            lambda: (local_codex,),
        )
        code, body, _ = await status.read_balances()
    assert code == 200
    merged = LiveSubscriptionBalances.model_validate_json(body)
    assert [(e.provider, e.account, e.node) for e in merged.entries] == [
        ("antigravity", "antigravity-388", "laptop-air"),
        ("claude", "claude", "air"),
        ("codex", "codex", "mini"),
    ]
    assert merged.unavailable_hosts == ()


async def test_host_status_peer_routes_validate_requests_replies_and_failures() -> None:
    now = datetime(2026, 12, 14, 3, tzinfo=UTC)
    reply_body: list[bytes] = [b'{"ok":true,"node":"air","harnesses":["meiva"],"release":null}']
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(200, content=reply_body[0])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        exchange = AgentMessagePeerExchange(client, lambda _node: httpx.URL("http://air.ts.net"))
        peer = HostStatusPeer(
            "mini",
            frozenset({"air"}),
            exchange,
            lambda: now,
            local_balances=lambda: (_ for _ in ()).throw(OSError("gone")),
        )
        observation = await peer.observations(frozenset({"air"}))
        assert observation.replies["air"].harnesses == (Harness.MEIVA,)
        assert "x-meiva-peer-host" not in seen_headers[0]

        for bad in (b'{"ok":false}', b"{}"):
            reply_body[0] = bad
            assert (await peer.observations(frozenset({"air"}))).unavailable_hosts == ("air",)
        for sender in ("mini", "removed"):
            raw = json.dumps({"sender_host": sender}).encode()
            assert (await peer.receive(raw))[0] == 400
            assert (await peer.receive_balances(raw))[0] == 400

        status, body, _ = await peer.receive(b"{}")
        assert status == 200 and HostStatusAck.model_validate_json(body).ok is True
        status, body, _ = await peer.receive(b"nope")
        assert (status, PeerErrorReply.model_validate_json(body)) == (
            400,
            PeerErrorReply(error="invalid host status request"),
        )
        status, body, _ = await peer.receive_balances(b"nope")
        assert (status, PeerErrorReply.model_validate_json(body)) == (
            400,
            PeerErrorReply(error="invalid host status request"),
        )
        status, body, _ = await peer.receive_balances(b"{}")
        assert (status, PeerErrorReply.model_validate_json(body)) == (
            503,
            PeerErrorReply(error="subscription balances are unavailable"),
        )
