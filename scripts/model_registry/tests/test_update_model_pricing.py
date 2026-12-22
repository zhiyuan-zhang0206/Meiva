from __future__ import annotations

from decimal import Decimal

import pytest

from scripts.model_registry import update_model_pricing as pricing_updater

_DEEPSEEK_TABLE = """
<html><main>
<table>
  <tr><td colspan="3">MODEL</td><td>deepseek-flash (1)</td><td>deepseek-v4-pro (2)</td></tr>
  <tr><td colspan="3">MODEL VERSION</td><td>DeepSeek-V4.1-Flash</td><td>DeepSeek-V4-Pro-0813</td></tr>
  <tr><td rowspan="6">PRICING (3)</td><td rowspan="2">1M INPUT TOKENS (CACHE HIT)</td><td>OFF-PEAK</td><td>$0.003</td><td>$0.022</td></tr>
  <tr><td>PEAK</td><td>$0.006</td><td>$0.044</td></tr>
  <tr><td rowspan="2">1M INPUT TOKENS (CACHE MISS)</td><td>OFF-PEAK</td><td>$0.15</td><td>$0.66</td></tr>
  <tr><td>PEAK</td><td>$0.3</td><td>$1.32</td></tr>
  <tr><td rowspan="2">1M OUTPUT TOKENS</td><td>OFF-PEAK</td><td>$0.6</td><td>$1.98</td></tr>
  <tr><td>PEAK</td><td>$1.2</td><td>$3.96</td></tr>
</table>
<p>Off-peak rates are half of the peak rates. Peak hours are 01:00 - 04:00 and 06:00 - 10:00 UTC, Monday through Friday (all other hours are off-peak).</p>
<p>(1) Use deepseek-flash as the model name. The legacy names deepseek-v4-flash and deepseek-v4-flash-vision-exp are still accepted, but the corresponding models have been retired, their requests are served by the DeepSeek-V4.1-Flash model and billed at the Flash price.</p>
<p>(2) After 12:00 Beijing Time on September 14, 2026, requests to deepseek-v4-pro will all be routed to V4.1 Flash and billed at the V4.1 Flash price.</p>
</main></html>
"""


def test_deepseek_parser_preserves_models_meters_and_decimal_units() -> None:
    catalog = pricing_updater.parse_deepseek_pricing(_DEEPSEEK_TABLE)
    prices = catalog.models

    assert catalog.peak_windows == (("01:00:00", "04:00:00"), ("06:00:00", "10:00:00"))
    assert list(prices) == ["deepseek-flash", "deepseek-v4-pro"]

    assert prices["deepseek-flash"].peak == pricing_updater.Rates(
        input=Decimal("0.3"),
        cache_read=Decimal("0.006"),
        output=Decimal("1.2"),
    )
    assert prices["deepseek-flash"].off_peak == pricing_updater.Rates(
        input=Decimal("0.15"),
        cache_read=Decimal("0.003"),
        output=Decimal("0.6"),
    )
    assert prices["deepseek-v4-pro"].peak == pricing_updater.Rates(
        input=Decimal("1.32"),
        cache_read=Decimal("0.044"),
        output=Decimal("3.96"),
    )
    assert prices["deepseek-v4-pro"].off_peak == pricing_updater.Rates(
        input=Decimal("0.66"),
        cache_read=Decimal("0.022"),
        output=Decimal("1.98"),
    )


def test_deepseek_parser_reports_column_annotations_without_reading_them() -> None:
    marked = pricing_updater.parse_deepseek_pricing(_DEEPSEEK_TABLE)
    unmarked = pricing_updater.parse_deepseek_pricing(
        _DEEPSEEK_TABLE.replace("deepseek-v4-pro (2)", "deepseek-v4-pro")
    )

    assert marked.models == unmarked.models
    assert set(marked.models) == {"deepseek-flash", "deepseek-v4-pro"}
    assert marked.annotations["deepseek-flash"] == pricing_updater.ColumnAnnotation(
        note="1", version="DeepSeek-V4.1-Flash"
    )
    assert marked.annotations["deepseek-v4-pro"] == pricing_updater.ColumnAnnotation(
        note="2", version="DeepSeek-V4-Pro-0813"
    )
    assert unmarked.annotations["deepseek-v4-pro"] == pricing_updater.ColumnAnnotation(
        note=None, version="DeepSeek-V4-Pro-0813"
    )


def test_deepseek_parser_rejects_a_missing_model_version_row() -> None:
    html = _DEEPSEEK_TABLE.replace(
        '<tr><td colspan="3">MODEL VERSION</td><td>DeepSeek-V4.1-Flash</td>'
        "<td>DeepSeek-V4-Pro-0813</td></tr>",
        "",
    )

    with pytest.raises(ValueError, match="MODEL VERSION"):
        pricing_updater.parse_deepseek_pricing(html)


def test_deepseek_parser_rejects_an_empty_column_label() -> None:
    html = _DEEPSEEK_TABLE.replace("deepseek-v4-pro (2)", "(2)")

    with pytest.raises(ValueError, match="empty model id"):
        pricing_updater.parse_deepseek_pricing(html)


def test_deepseek_parser_fails_closed_when_a_meter_disappears() -> None:
    html = _DEEPSEEK_TABLE.replace(
        '<tr><td rowspan="2">1M OUTPUT TOKENS</td><td>OFF-PEAK</td><td>$0.6</td><td>$1.98</td></tr>',
        "",
    )

    with pytest.raises(ValueError, match="OUTPUT"):
        pricing_updater.parse_deepseek_pricing(html)


def test_deepseek_parser_rejects_an_unannounced_peak_ratio() -> None:
    html = _DEEPSEEK_TABLE.replace("$3.96", "$3.95")

    with pytest.raises(ValueError, match="half of peak"):
        pricing_updater.parse_deepseek_pricing(html)


def test_deepseek_parser_rejects_a_missing_peak_hour_statement() -> None:
    html = _DEEPSEEK_TABLE.replace(
        "Peak hours are 01:00 - 04:00 and 06:00 - 10:00 UTC,",
        "Peak hours are documented elsewhere.",
    )

    with pytest.raises(ValueError, match="peak-hour"):
        pricing_updater.parse_deepseek_pricing(html)


@pytest.mark.parametrize("bad_price", ["0.003", "$Infinity"])
def test_deepseek_parser_requires_finite_dollar_prices(bad_price: str) -> None:
    html = _DEEPSEEK_TABLE.replace("<td>$0.003</td>", f"<td>{bad_price}</td>")

    with pytest.raises(ValueError, match="invalid USD"):
        pricing_updater.parse_deepseek_pricing(html)


def test_deepseek_parser_rejects_duplicate_meter_rows() -> None:
    duplicate = (
        '<tr><td rowspan="2">1M INPUT TOKENS (CACHE HIT)</td>'
        "<td>OFF-PEAK</td><td>$0.003</td><td>$0.022</td></tr>"
        "<tr><td>PEAK</td><td>$0.006</td><td>$0.044</td></tr>"
    )
    html = _DEEPSEEK_TABLE.replace("</table>", f"{duplicate}</table>")

    with pytest.raises(ValueError, match="duplicate CACHE_READ"):
        pricing_updater.parse_deepseek_pricing(html)


@pytest.mark.parametrize("band", ["OFF-PEAK", "STANDARD", "FLAT PRICE"])
def test_deepseek_parser_rejects_an_unknown_pricing_meter(band: str) -> None:
    unknown = (
        '<tr><td rowspan="2">1M REASONING TOKENS</td>'
        f"<td>{band}</td><td>$0.10</td><td>$0.10</td></tr>"
        "<tr><td>PEAK</td><td>$0.20</td><td>$0.20</td></tr>"
    )
    html = _DEEPSEEK_TABLE.replace("</table>", f"{unknown}</table>")

    with pytest.raises(ValueError, match="unknown DeepSeek pricing meter"):
        pricing_updater.parse_deepseek_pricing(html)
