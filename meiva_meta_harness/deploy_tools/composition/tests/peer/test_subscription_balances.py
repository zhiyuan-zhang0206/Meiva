import asyncio
import json
import stat
import sys
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shlex import quote

import httpx

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.status import (
    LiveSubscriptionBalances,
    SubscriptionAccount,
    SubscriptionBalance,
    SubscriptionWindow,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    HostConfig,
    read_config,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.subscription_balances import (
    LocalSubscriptionBalances,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity import (
    prepare_host_balances,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.provider_settings import (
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
from meiva_meta_harness.harness import RateLimitObserved
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply
from meiva_meta_harness.host.net.read_snapshot import PeerRead


def _local_balances(
    home: Path,
    node: str,
    accounts: tuple[SubscriptionAccount, ...],
    clock: Callable[[], datetime],
    *,
    antigravity: tuple[Path, Path] | None = None,
    codex: tuple[Path, Path] | None = None,
    claude: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> LocalSubscriptionBalances:
    database = prepare_host_balances(home, node, darwin=False)
    return LocalSubscriptionBalances(
        node,
        accounts,
        clock,
        database.local_host_balances,
        database.persist_balance,
        antigravity=antigravity,
        codex=codex,
        claude=claude,
        environ={} if environ is None else environ,
    )


async def test_claude_balance_retains_original_observation_age_and_drops_spend(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    account = SubscriptionAccount(provider="claude", account="fixture")
    unexpected = SubscriptionAccount(provider="claude", account="different")
    now = datetime(2026, 12, 14, 3, tzinfo=UTC)
    first = now
    store = _local_balances(home, "mini", (account,), lambda: now)
    [empty] = store.read()
    assert not empty.windows and empty.observed_at is None
    await store.observe_claude(unexpected, RateLimitObserved("allowed", 0.5, None, "seven_day"))
    await store.observe_claude(account, RateLimitObserved("allowed", 0.5, None, "overage"))
    await store.observe_claude(account, RateLimitObserved("allowed", 1.3, None, "five_hour"))
    assert prepare_host_balances(home, "mini", darwin=False).local_host_balances() == ()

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
    stale_laptop_air = SubscriptionBalance(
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
    merged = status._merge_balances((live,), _peers(now, stale_laptop_air))
    assert [(entry.node, entry.account, len(entry.windows)) for entry in merged.entries] == [
        ("main-mini", "antigravity-388", 4)
    ]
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
        (),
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


def test_antigravity_launcher_parser_accepts_the_balance_probe_argv(tmp_path: Path) -> None:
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
        (),
        lambda: now,
        antigravity=(executable, agy_home),
    )
    assert store.refresh_antigravity_once() is True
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
    status = HostStatusService(
        "main-mini", frozenset({"mini", "air", "laptop-air"}), lambda: now, None, lambda: (older_codex,)
    )
    merged = status._merge_balances(
        (older_codex,), _peers(now, fresher_codex, unavailable=("office-mini",))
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
        async with asyncio.timeout(2.0):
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


def test_expired_synthetic_antigravity_persists_and_beats_older_peer_reading(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve() / "home"
    home.mkdir(mode=0o700)
    agy_home = tmp_path.resolve() / "agy-home"
    agy_home.mkdir(mode=0o755)
    now = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)
    synthetic = SubscriptionBalance(
        node="main-mini",
        provider="antigravity",
        account="antigravity",
        observed_at=now - timedelta(hours=2),
        expires_at=now - timedelta(hours=1, minutes=30),
        windows=(
            SubscriptionWindow(
                group="gemini", name="session", duration_minutes=300, remaining_percent=70.0
            ),
        ),
    )
    store = _local_balances(
        home,
        "main-mini",
        (),
        lambda: now,
        antigravity=(agy_home / "agy", agy_home),
    )
    assert store.persist(synthetic)
    rows = store.read()
    assert len(rows) == 1
    assert rows[0].observed_at == synthetic.observed_at
    assert rows[0].windows[0].remaining_percent == 70.0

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
        store.read,
    )
    merged = status._merge_balances(store.read(), _peers(now, much_older_air))
    assert [(e.node, e.account, e.windows[0].remaining_percent) for e in merged.entries] == [
        ("main-mini", "antigravity-388", 70.0)
    ]


def test_codex_background_probe_persists_to_host_db(tmp_path: Path) -> None:
    home = tmp_path.resolve() / "home"
    home.mkdir(mode=0o700)
    user_home = tmp_path.resolve() / "user-home"
    user_home.mkdir(mode=0o755)
    fake_script = tmp_path.resolve() / "fake_codex.py"
    _ = fake_script.write_text(
        "import json, os, sys\n"
        "assert 'CODEX_HOME' not in os.environ\n"
        "for expected in ('initialize', 'account/rateLimits/read'):\n"
        "    call = json.loads(sys.stdin.readline())\n"
        "    assert call['method'] == expected\n"
        "    res = {'rateLimitsByLimitId': {'codex': {'primary': {'usedPercent': 22, 'windowDurationMins': 300}}}} if expected == 'account/rateLimits/read' else {}\n"
        "    print(json.dumps({'id': call['id'], 'result': res}), flush=True)\n",
        encoding="utf-8",
    )
    fake_codex = tmp_path.resolve() / "codex"
    _ = fake_codex.write_text(
        f'#!/bin/sh\nexec {quote(sys.executable)} {quote(str(fake_script))} "$@"\n',
        encoding="utf-8",
    )
    fake_codex.chmod(stat.S_IRWXU)
    now = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)
    account = SubscriptionAccount(provider="codex", account="codex-52")
    store = _local_balances(
        home,
        "laptop-air",
        (account,),
        lambda: now,
        codex=(fake_codex, user_home),
    )
    assert store.refresh_codex_once() is True
    [reading] = store.read()
    assert reading.account == "codex-52"
    assert reading.windows[0].remaining_percent == 78.0
    restarted = _local_balances(home, "laptop-air", (account,), lambda: now)
    assert restarted.read() == (reading,)


def test_antigravity_probe_logs_warnings_and_passes_launchd_env(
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
        (),
        lambda: now,
        antigravity=(fake_agy, agy_home),
        environ={"PATH": "/usr/bin:/bin", "TMPDIR": custom_tmp, "LANG": "en_US.UTF-8"},
    )
    messages: list[str] = []
    sink_id = logger.add(lambda msg: messages.append(str(msg)), level="WARNING")
    try:
        assert store.refresh_antigravity_once() is False
    finally:
        logger.remove(sink_id)
    assert any("status 1: auth expired" in entry for entry in messages)
    captured = env_dump.read_text(encoding="utf-8").split("|")
    assert captured[0] == str(agy_home)
    assert "/usr/bin:/bin" in captured[1]
    assert str(agy_home / ".local" / "bin") in captured[1]
    assert captured[2] == custom_tmp
    assert captured[3] == "en_US.UTF-8"

    past_reset = SubscriptionBalance(
        node="main-mini",
        provider="antigravity",
        account="antigravity",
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
        (),
        lambda: now,
        antigravity=(fake_agy, agy_home),
    )
    assert store_after_cooldown.refresh_antigravity_once() is True
    [refreshed] = store_after_cooldown.read()
    assert refreshed.windows[0].remaining_percent == 95.0


async def test_synthetic_codex_and_claude_discovery_and_observer_without_managed_creds(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve() / "home"
    home.mkdir(mode=0o700)
    user_home = tmp_path.resolve() / "user-home"
    user_home.mkdir(mode=0o755)
    fake_script = tmp_path.resolve() / "fake_codex.py"
    _ = fake_script.write_text(
        "import json, os, sys\n"
        "assert 'CODEX_HOME' not in os.environ\n"
        "for expected in ('initialize', 'account/rateLimits/read'):\n"
        "    call = json.loads(sys.stdin.readline())\n"
        "    res = {'rateLimitsByLimitId': {'codex': {'primary': {'usedPercent': 10, 'windowDurationMins': 300}}}} if expected == 'account/rateLimits/read' else {}\n"
        "    print(json.dumps({'id': call['id'], 'result': res}), flush=True)\n",
        encoding="utf-8",
    )
    fake_codex = tmp_path.resolve() / "codex"
    _ = fake_codex.write_text(
        f'#!/bin/sh\nexec {quote(sys.executable)} {quote(str(fake_script))} "$@"\n',
        encoding="utf-8",
    )
    fake_codex.chmod(stat.S_IRWXU)
    fake_claude = tmp_path.resolve() / "claude"
    _ = fake_claude.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_claude.chmod(stat.S_IRWXU)

    now = datetime(2026, 12, 16, 2, 0, tzinfo=UTC)
    store = _local_balances(
        home,
        "main-mini",
        (),
        lambda: now,
        codex=(fake_codex, user_home),
        claude=fake_claude,
    )
    assert store.refresh_codex_once() is True
    await store.observe_claude(
        SubscriptionAccount(provider="claude", account="claude"),
        RateLimitObserved("allowed", 0.3, None, "five_hour"),
    )
    rows = {(row.provider, row.account): row for row in store.read()}
    assert set(rows) == {("codex", "codex"), ("claude", "claude")}
    assert rows[("codex", "codex")].windows[0].remaining_percent == 90.0
    assert rows[("claude", "claude")].windows[0].remaining_percent == 70.0

    birth_dir = tmp_path / "birth"
    birth_dir.mkdir()
    request, _agent = birth_fixture(birth_dir)
    node = read_config(request.config, home=request.home)
    unpinned_node = HostConfig.model_validate(
        {
            **node.model_dump(mode="python"),
            "claude": fake_claude,
            "subscription_balances": (),
            "claude_balance_source": None,
        }
    )
    observer = _local_balances(
        request.home, unpinned_node.node, (), lambda: now, claude=fake_claude
    )
    harness_cfg = harness_config(
        unpinned_node,
        request.home,
        unpinned_node.agents[0],
        {"HOME": str(user_home)},
        parent_environ={"HOME": str(user_home)},
        user_home=user_home,
        meiva_home=user_home,
        balances=observer,
    )
    assert harness_cfg.harness is Harness.CLAUDE_CODE
    assert harness_cfg.observe_claude_rate_limit is not None
    await harness_cfg.observe_claude_rate_limit(
        RateLimitObserved("allowed", 0.2, None, "seven_day")
    )
    reader = _local_balances(
        request.home,
        unpinned_node.node,
        (),
        lambda: now,
        claude=fake_claude,
    )
    [observed] = reader.read()
    assert (observed.provider, observed.account, observed.windows[0].remaining_percent) == (
        "claude",
        "claude",
        80.0,
    )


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
    reply_body: list[bytes] = [b'{"ok":true,"node":"air","harnesses":["meiva"]}']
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
