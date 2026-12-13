from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from base.api_contracts.status import SubscriptionAccount, SubscriptionBalance, SubscriptionProvider
from base.sessions.pty.screen import PtyScreen
from meiva_builtins.plugins.meiva_usage.owner_snapshot import build_snapshot, publish_snapshot
from meiva_builtins.plugins.meiva_usage.types import UsageProbeError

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
