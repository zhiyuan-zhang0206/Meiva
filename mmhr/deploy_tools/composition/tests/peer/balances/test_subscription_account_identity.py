import json
import stat
import sys
from base64 import urlsafe_b64encode
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from textwrap import dedent

import pytest

from base.api_contracts.host.transport.status import (
    BalanceRateLimitedError,
    SubscriptionBalance,
    SubscriptionProvider,
    subscription_account_key,
)
from base.lm.harness import RateLimitObserved
from mmhr.agent_host.invocation.host_runtime.host_db.subscription_balances import (
    CodexAuthIdentity,
    LocalSubscriptionBalances,
    read_codex_auth_identity,
)
from mmhr.agent_host.invocation.host_runtime.interactions.activity import (
    prepare_host_balances,
)
from mmhr.agent_host.invocation.host_runtime.user_views.host_status import (
    HostStatusService,
    PeerBalances,
)
from mmhr.host.net.read_snapshot import PeerRead

_NOW = datetime(2026, 12, 21, 20, 0, tzinfo=UTC)
_EMAIL = "Shared@Example.com"
_USER = "user-751a"


def _balances(
    root: Path,
    node: str,
    *,
    aliases: Mapping[SubscriptionProvider, str] | None = None,
    codex: tuple[Path, Path] | None = None,
    claude: tuple[Path, Path] | None = None,
    clock: Callable[[], datetime] = lambda: _NOW,
) -> LocalSubscriptionBalances:
    database = prepare_host_balances(root / "meiva", node, darwin=False)
    return LocalSubscriptionBalances(
        node,
        {} if aliases is None else aliases,
        clock,
        database.local_host_balances,
        database.persist_balance,
        database.discard_prior_accounts,
        codex=codex,
        claude=claude,
    )


def _script(path: Path, body: str) -> Path:
    _ = path.write_text(f"#!{sys.executable}\n{dedent(body)}", encoding="utf-8")
    path.chmod(stat.S_IRWXU)
    return path


def _codex_host(root: Path, *, user_id: str | None, email: str) -> tuple[Path, Path]:
    """A Host whose fake `codex app-server` answers `account/read` like the given CLI version."""
    root.mkdir(parents=True)
    account_read = {
        "requiresOpenaiAuth": True,
        "account": {"type": "chatgpt", "email": email},
        "userId": user_id,
    }
    rates = {"rateLimits": {"primary": {"usedPercent": 40, "windowDurationMins": 10080}}}
    _ = (root / "replies.json").write_text(
        json.dumps({"account/read": account_read, "account/rateLimits/read": rates}),
        encoding="utf-8",
    )
    executable = _script(
        root / "codex",
        """
        import json, os, sys
        from pathlib import Path

        replies = json.loads((Path(os.environ["HOME"]) / "replies.json").read_text())
        for line in sys.stdin:
            call = json.loads(line)
            if "id" in call:
                result = replies.get(call["method"], {})
                print(json.dumps({"id": call["id"], "result": result}), flush=True)
        """,
    )
    return executable, root


def _store_codex_login(user_home: Path, claims: Mapping[str, object] | str) -> None:
    def segment(value: object) -> str:
        return urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    payload = claims if isinstance(claims, str) else segment(claims)
    id_token = f"{segment({'alg': 'none'})}.{payload}.signature"
    codex_home = user_home / ".codex"
    codex_home.mkdir(parents=True, exist_ok=True)
    _ = (codex_home / "auth.json").write_text(
        json.dumps({"auth_mode": "chatgpt", "tokens": {"id_token": id_token}}),
        encoding="utf-8",
    )


def _login_claims(user_id: str, email: str) -> dict[str, object]:
    return {"email": email, "https://api.openai.com/auth": {"chatgpt_user_id": user_id}}


async def _probed_codex_account(codex: tuple[Path, Path], node: str) -> str:
    store = _balances(codex[1], node, codex=codex)
    assert await store.refresh("codex")
    [reading] = store.read()
    return reading.account


def _merged(*rows: SubscriptionBalance) -> tuple[SubscriptionBalance, ...]:
    local, *peers = rows
    status = HostStatusService(local.node, frozenset(row.node for row in rows), lambda: _NOW, None)
    peer_read = PeerRead(
        {
            row.node: PeerBalances(
                node=row.node, observed_at=_NOW, unavailable_hosts=(), entries=(row,)
            )
            for row in peers
        },
        (),
    )
    return status._merge_balances((local,), peer_read).entries


async def test_codex_cli_versions_with_and_without_user_id_share_one_account(
    tmp_path: Path,
) -> None:
    current = _codex_host(tmp_path / "office-mini", user_id=_USER, email=_EMAIL)
    older = _codex_host(tmp_path / "main-mini", user_id=None, email=_EMAIL)
    _store_codex_login(older[1], _login_claims(_USER, " shared@example.COM "))

    accounts = [
        await _probed_codex_account(current, "office-mini"),
        await _probed_codex_account(older, "main-mini"),
    ]
    assert accounts == [subscription_account_key(_USER, kind="user")] * 2

    rows = [
        _balances(codex[1], node, codex=codex).read()[0]
        for codex, node in ((current, "office-mini"), (older, "main-mini"))
    ]
    assert len(_merged(*rows)) == 1


async def test_distinct_codex_users_sharing_an_email_stay_separate(tmp_path: Path) -> None:
    first = _codex_host(tmp_path / "first", user_id="user-one", email=_EMAIL)
    second = _codex_host(tmp_path / "second", user_id=None, email=_EMAIL)
    _store_codex_login(second[1], _login_claims("user-two", _EMAIL))

    accounts = {
        await _probed_codex_account(first, "first"),
        await _probed_codex_account(second, "second"),
    }
    assert accounts == {
        subscription_account_key("user-one", kind="user"),
        subscription_account_key("user-two", kind="user"),
    }


async def test_codex_auth_file_is_used_only_for_the_same_login(tmp_path: Path) -> None:
    email_key = subscription_account_key(_EMAIL, kind="email")
    stale = _codex_host(tmp_path / "stale", user_id=None, email=_EMAIL)
    _store_codex_login(stale[1], _login_claims(_USER, "someone-else@example.com"))
    assert await _probed_codex_account(stale, "stale") == email_key

    corrupt = _codex_host(tmp_path / "corrupt", user_id=None, email=_EMAIL)
    _store_codex_login(corrupt[1], "not-base64-json")
    assert await _probed_codex_account(corrupt, "corrupt") == email_key

    missing = _codex_host(tmp_path / "missing", user_id=None, email=_EMAIL)
    assert await _probed_codex_account(missing, "missing") == email_key


def test_codex_auth_identity_reads_only_complete_login_claims(tmp_path: Path) -> None:
    _store_codex_login(tmp_path, _login_claims(_USER, _EMAIL))
    assert read_codex_auth_identity(tmp_path / ".codex") == CodexAuthIdentity(_USER, _EMAIL)
    _store_codex_login(tmp_path, {"email": _EMAIL})
    assert read_codex_auth_identity(tmp_path / ".codex") is None
    _ = (tmp_path / ".codex" / "auth.json").write_text("{", encoding="utf-8")
    assert read_codex_auth_identity(tmp_path / ".codex") is None


def _claude_host(root: Path, status: object) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    _ = (root / "auth-status.json").write_text(json.dumps(status), encoding="utf-8")
    _ = (root / "usage.json").write_text(
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "num_turns": 0,
                "is_error": False,
                "result": "Current week (all models): 12% used",
            }
        ),
        encoding="utf-8",
    )
    executable = _script(
        root / "claude",
        r"""
        import os, sys
        from pathlib import Path

        home = Path(os.environ["HOME"])
        args = sys.argv[1:]
        with (home / "calls").open("a") as calls:
            calls.write(args[0] + "\n")
        if args == ["auth", "status", "--json"]:
            print((home / "auth-status.json").read_text())
            if (home / "hide-executable").exists():
                Path(__file__).rename(home / "hidden-claude")
        else:
            assert args[:4] == ["-p", "/usage", "--output-format", "json"]
            assert "--bare" not in args and "--disable-slash-commands" not in args
            assert Path.cwd().samefile(home)
            if (home / "usage-error").exists():
                sys.exit(1)
            print((home / "usage.json").read_text())
        """,
    )
    return executable, root


def _claude_calls(root: Path) -> list[str]:
    calls = root / "calls"
    return calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []


async def _observe_weekly(store: LocalSubscriptionBalances, account_key: str | None) -> None:
    reset = int((_NOW + timedelta(days=3)).timestamp())
    await store.observe_claude(
        RateLimitObserved("allowed", 0.89, reset, "seven_day", account_key=account_key)
    )


async def test_claude_sign_out_discards_the_stale_aliased_reading(tmp_path: Path) -> None:
    now = _NOW
    host = _claude_host(tmp_path, {"loggedIn": False, "authMethod": "none"})
    store = _balances(
        tmp_path, "host-a", aliases={"claude": "claude-managed"}, claude=host, clock=lambda: now
    )
    await _observe_weekly(store, None)
    [reading] = store.read()
    assert reading.account == "claude-managed"

    now += timedelta(minutes=31)
    assert await store.refresh("claude")
    assert store.read_stored() == ()
    assert store.read() == ()
    now += timedelta(minutes=1)
    assert await store.refresh("claude")
    assert _claude_calls(tmp_path) == ["auth"]


async def test_claude_account_switch_discards_prior_reading_before_usage(tmp_path: Path) -> None:
    now = _NOW
    host = _claude_host(tmp_path, {"loggedIn": True, "authMethod": "claude.ai", "email": _EMAIL})
    store = _balances(
        tmp_path, "host-a", aliases={"claude": "claude-managed"}, claude=host, clock=lambda: now
    )
    await _observe_weekly(store, None)
    assert [row.account for row in store.read()] == ["claude-managed"]

    # A failed fetch still removes the former account's reading once auth confirms the switch.
    error = tmp_path / "usage-error"
    error.touch()
    now += timedelta(minutes=31)
    with pytest.raises(BalanceRateLimitedError, match="no usable windows"):
        _ = await store.refresh_checked("claude")
    assert store.read_stored() == ()
    assert _claude_calls(tmp_path) == ["auth", "-p"]

    now += timedelta(minutes=5)
    error.unlink()
    assert await store.refresh("claude")
    [reading] = store.read()
    assert reading.account == subscription_account_key(_EMAIL, kind="email")
    assert reading.windows[0].remaining_percent == 88.0


@pytest.mark.parametrize("status", [{"authMethod": "none"}, {"loggedIn": True}])
async def test_claude_unconfirmed_login_keeps_the_reading(
    tmp_path: Path, status: dict[str, object]
) -> None:
    now = _NOW
    store = _balances(
        tmp_path,
        "host-a",
        aliases={"claude": "claude-managed"},
        claude=_claude_host(tmp_path, status),
        clock=lambda: now,
    )
    await _observe_weekly(store, None)
    now += timedelta(minutes=31)
    with pytest.raises(BalanceRateLimitedError, match="login status"):
        _ = await store.refresh_checked("claude")
    assert [row.account for row in store.read()] == ["claude-managed"]
    assert _claude_calls(tmp_path) == ["auth"]


def test_claude_offers_to_probe_with_an_empty_database(tmp_path: Path) -> None:
    store = _balances(tmp_path, "host-a", claude=(tmp_path / "claude", tmp_path))
    assert store.offers() == (("claude", subscription_account_key("host-a", kind="host")),)


async def test_claude_recent_passive_sample_and_manual_usage_share_one_account(
    tmp_path: Path,
) -> None:
    now = _NOW
    host = _claude_host(tmp_path, {"loggedIn": True, "authMethod": "claude.ai", "email": _EMAIL})
    store = _balances(tmp_path, "host-a", claude=host, clock=lambda: now)
    account = subscription_account_key(_EMAIL, kind="email")
    await _observe_weekly(store, account)
    assert store.offers() == (("claude", account),)
    assert await store.refresh_checked("claude")
    assert await store.refresh_checked("claude", force=True)
    assert _claude_calls(tmp_path) == []

    now += timedelta(minutes=1)
    assert await store.refresh_checked("claude", force=True)
    assert _claude_calls(tmp_path) == ["auth", "-p"]
    [active] = store.read()
    assert active.account == account
    assert active.windows[0].remaining_percent == 88.0

    now += timedelta(seconds=30)
    await store.observe_claude(
        RateLimitObserved("allowed", 0.125, None, "five_hour", account_key=account)
    )
    assert await store.refresh_checked("claude", force=True)
    assert _claude_calls(tmp_path) == ["auth", "-p"]
    [combined] = store.read()
    assert combined.account == account
    assert combined.observed_at == active.observed_at
    assert [(window.name, window.remaining_percent) for window in combined.windows] == [
        ("session", 87.5),
        ("weekly", 88.0),
    ]


async def test_claude_unparseable_usage_retains_reading_and_cools_down_provider(
    tmp_path: Path,
) -> None:
    now = _NOW
    host = _claude_host(tmp_path, {"loggedIn": True, "authMethod": "claude.ai", "email": _EMAIL})
    store = _balances(tmp_path, "host-a", claude=host, clock=lambda: now)
    await _observe_weekly(store, subscription_account_key(_EMAIL, kind="email"))
    old = store.read()
    _ = (tmp_path / "usage.json").write_text("[]", encoding="utf-8")

    now += timedelta(minutes=31)
    with pytest.raises(BalanceRateLimitedError, match="no usable windows"):
        _ = await store.refresh_checked("claude")
    assert store.read() == old

    now += timedelta(minutes=4, seconds=59)
    with pytest.raises(BalanceRateLimitedError, match="cooling down"):
        _ = await store.refresh_checked("claude", force=True)
    assert _claude_calls(tmp_path) == ["auth", "-p"]

    now += timedelta(seconds=1)
    with pytest.raises(BalanceRateLimitedError, match="no usable windows"):
        _ = await store.refresh_checked("claude")
    assert _claude_calls(tmp_path) == ["auth", "-p", "auth", "-p"]
    assert store.read() == old


async def test_claude_missing_usage_executable_allows_retry_after_one_minute(
    tmp_path: Path,
) -> None:
    now = _NOW
    host = _claude_host(tmp_path, {"loggedIn": True, "authMethod": "claude.ai", "email": _EMAIL})
    store = _balances(tmp_path, "host-a", claude=host, clock=lambda: now)
    trigger = tmp_path / "hide-executable"
    trigger.touch()

    assert not await store.refresh_checked("claude")
    assert _claude_calls(tmp_path) == ["auth"]
    assert store.read() == ()
    trigger.unlink()
    _ = (tmp_path / "hidden-claude").rename(host[0])

    now += timedelta(seconds=59)
    assert not await store.refresh_checked("claude", force=True)
    assert _claude_calls(tmp_path) == ["auth"]

    now += timedelta(seconds=1)
    assert await store.refresh_checked("claude", force=True)
    assert _claude_calls(tmp_path) == ["auth", "auth", "-p"]
    assert len(store.read()) == 1
