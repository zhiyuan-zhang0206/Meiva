import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shlex import quote

import pytest

from base.api_contracts.status import SubscriptionAccount, SubscriptionBalance, SubscriptionProvider
from base.sessions.pty.screen import PtyScreen
from meiva_builtins.plugins.meiva_usage.host_snapshot import build_snapshot, publish_snapshot
from meiva_builtins.plugins.meiva_usage.types import UsageProbeError
from services.agent_runner.agent_host.invocation.host_runtime.host_db import (
    ensure_host_db,
    host_db_connection,
    read_outbox_since,
    read_subscription_balances,
)

_NOW = datetime(2026, 12, 1, 6, tzinfo=UTC)
_CODEX = b"""{"rateLimits":{"primary":{"usedPercent":100,"windowDurationMins":300,
    "resetsAt":"2026-12-01T08:00:00Z"},"secondary":{"usedPercent":10,"windowDurationMins":10080},
    "credits":{"balance":"do not transfer"},"providerPrivate":"do not transfer"}}"""


def _panel(provider: str) -> str:
    fixture = Path(__file__).parents[1] / "probes" / "tests" / "fixtures" / f"{provider}-usage.ansi"
    screen = PtyScreen(cols=132, rows=50)
    screen.feed(fixture.read_bytes().replace(b"\n", b"\r\n"))
    return screen.render(scrollback=False)


@pytest.mark.parametrize(
    ("provider", "fixture", "percent"),
    [("claude", "claude", [87]), ("antigravity", "agy", [73.75, 19.96, 0])],
)
def test_official_panel_reads_provider_windows(
    provider: SubscriptionProvider, fixture: str, percent: list[float]
) -> None:
    account = SubscriptionAccount(provider=provider, account="fixture")
    result = build_snapshot(account, "mini", _panel(fixture), _NOW, timedelta(minutes=30))
    assert [window.remaining_percent for window in result.windows] == pytest.approx(percent)
    assert result.windows[0].resets_at is not None
    assert result.observed_at == _NOW


def test_publisher_writes_only_numeric_codex_quota(tmp_path: Path) -> None:
    account = SubscriptionAccount(account="example", provider="codex")
    home = tmp_path.resolve()
    publish_snapshot(home, account, "mini", _CODEX, _NOW, 30)
    receipt = home / "subscription-balances" / "codex-example.json"
    raw = receipt.read_bytes()
    assert receipt.stat().st_mode & 0o777 == 0o600
    assert b"do not transfer" not in raw
    balance = SubscriptionBalance.model_validate_json(raw)
    assert [window.remaining_percent for window in balance.windows] == [0, 90]
    assert balance.windows[0].resets_at == _NOW + timedelta(hours=2)
    assert balance.expires_at == _NOW + timedelta(minutes=30)
    with pytest.raises(UsageProbeError):
        publish_snapshot(home, account, "mini", b"{}", _NOW, 30)
    assert receipt.read_bytes() == raw


def test_antigravity_json_uses_only_subscription_windows(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    account = SubscriptionAccount(account="example", provider="antigravity")
    payload = {
        "status": "SUCCESS",
        "num_turns": 0,
        "response": "discarded display output",
        "command": {
            "name": "usage",
            "data": {
                "account": "discarded provider identity",
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "window": "weekly",
                                "remaining_fraction": 0,
                                "reset_time": "2026-12-06T08:00:00Z",
                            },
                            {"window": "5h", "remaining_fraction": 0.99, "disabled": True},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {"window": "weekly", "remaining_amount": 50},
                            {
                                "window": "5h",
                                "remaining_fraction": 0.75,
                                "reset_time": "1970-01-01T00:00:00Z",
                            },
                        ],
                    },
                    {
                        "name": "Metered credit",
                        "buckets": [{"window": "weekly", "remaining_fraction": 1}],
                    },
                ],
            },
        },
    }
    publish_snapshot(
        home, account, "mini", json.dumps(payload).encode(), _NOW, 20, antigravity_json=True
    )
    path = home / "subscription-balances" / "antigravity-example.json"
    raw = path.read_bytes()
    assert b"discarded" not in raw
    result = SubscriptionBalance.model_validate_json(raw)
    assert [(item.group, item.name, item.remaining_percent) for item in result.windows] == [
        ("gemini", "weekly", 0),
        ("claude_gpt", "session", 75),
    ]
    assert result.windows[0].resets_at == datetime(2026, 12, 6, 8, tzinfo=UTC)
    assert result.windows[1].resets_at is None

    payload["num_turns"] = 1
    with pytest.raises(UsageProbeError, match="quota-only"):
        publish_snapshot(
            home, account, "mini", json.dumps(payload).encode(), _NOW, 20, antigravity_json=True
        )
    assert path.read_bytes() == raw


def test_managed_codex_refresh_uses_only_the_bound_app_server(tmp_path: Path) -> None:
    home = tmp_path.resolve() / "host"
    profile = tmp_path.resolve() / "provider"
    home.mkdir()
    profile.mkdir()
    executable = tmp_path.resolve() / "codex"
    fake = tmp_path.resolve() / "app_server.py"
    _ = fake.write_text(
        """
import json
import os
import sys
from pathlib import Path

assert sys.argv[1:] == ["app-server"]
assert not (set(os.environ) & {"OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"})
assert Path(os.environ["HOME"]).name == "host"
profile = Path(os.environ["CODEX_HOME"])
assert profile.name == "provider"
methods = []
for expected in ("initialize", "account/rateLimits/read"):
    call = json.loads(sys.stdin.readline())
    assert call["method"] == expected
    methods.append(call["method"])
    (profile/"requests.json").write_text(json.dumps(methods))
    result = {"rateLimitsByLimitId": {
        "another": {"primary": {"usedPercent": 99}},
        "codex": {"limitId": "codex", "secondary": {"usedPercent": 63, "windowDurationMins": 10080}},
    }} if len(methods) == 2 else {}
    print(json.dumps({"id": call["id"], "result": result}), flush=True)
"""
    )
    _ = executable.write_text(f'#!/bin/sh\nexec {quote(sys.executable)} {quote(str(fake))} "$@"\n')
    executable.chmod(0o700)
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "meiva_builtins.plugins.meiva_usage.host_snapshot",
            "--host-home",
            str(home),
            "--node",
            "mini",
            "--provider",
            "codex",
            "--account",
            "fixture",
            "--managed-codex-home",
            str(profile),
            "--managed-codex-executable",
            str(executable),
            "--valid-minutes",
            "15",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode()
    assert (profile / "requests.json").read_text() == '["initialize", "account/rateLimits/read"]'
    observed = SubscriptionBalance.model_validate_json(
        (home / "subscription-balances" / "codex-fixture.json").read_bytes()
    )
    [window] = observed.windows
    assert window.name == "secondary" and window.remaining_percent == 37
    assert observed.observed_at is not None and observed.expires_at is not None
    assert observed.expires_at - observed.observed_at == timedelta(minutes=15)


def test_host_snapshot_replicates_to_host_db_and_outbox(tmp_path: Path) -> None:
    home = tmp_path.resolve() / "host"
    home.mkdir()
    host_db = ensure_host_db(home / "state")
    account = SubscriptionAccount(account="codex-52", provider="codex")
    publish_snapshot(home, account, "macbook-air", _CODEX, _NOW, 30)
    with host_db_connection(host_db, read_only=True) as conn:
        rows = read_subscription_balances(conn)
        events, _ = read_outbox_since(conn, since_seq=0)
    assert len(rows) == 1
    assert rows[0].provider == "codex"
    assert rows[0].account == "codex-52"
    assert rows[0].node == "macbook-air"
    assert [w.remaining_percent for w in rows[0].windows] == [0, 90]
    assert len(events) == 1
    assert events[0].kind == "subscription_balance"
    assert events[0].entity_key == "codex:codex-52"


def test_host_snapshot_rejects_legacy_owner_home_flag(tmp_path: Path) -> None:
    home = tmp_path.resolve() / "host"
    home.mkdir()
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "meiva_builtins.plugins.meiva_usage.host_snapshot",
            "--host-home",
            str(home),
            # domain-owner-ok: verifies removed --owner-home CLI flag is rejected
            "--owner-home",
            str(home),
            "--node",
            "mini",
            "--provider",
            "codex",
            "--account",
            "compat",
            "--observed-at",
            "2026-12-01T06:00:00Z",
            "--valid-minutes",
            "30",
        ],
        input=_CODEX,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 2
    # domain-owner-ok: verifies removed --owner-home CLI flag is rejected
    assert "unrecognized arguments: --owner-home" in result.stderr.decode()
