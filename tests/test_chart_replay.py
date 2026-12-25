"""The chart must select the same closed input as the existing historical CLI."""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from quantos.backtest import Settings, replay
from quantos.backtest.cli import main
from quantos.chart.candles import Candle
from quantos.chart.replay import chart_replay, closed_csv

HOUR = 3_600_000
START = datetime(2025, 11, 2, 4, tzinfo=UTC)
OPTIONS = Settings(fast=1, slow=2, cash=1000, units=2, fee_bps=100, slip_bps=100)


def bars(start=START):
    # Four completed hours followed by one live hour. The fourth close
    # generates a buy that must stay unfilled until a fifth bar is final.
    result = []
    for i, (opening, closing) in enumerate([(95, 99), (100, 105), (110, 95), (130, 108), (90, 80)]):
        opened = int(start.timestamp()) * 1000 + i * HOUR
        watermark = opened + (HOUR if i < 4 else 100)
        result.append(
            Candle(
                symbol="BTCUSDT",
                interval="1h",
                open_ms=opened,
                close_ms=opened + HOUR - 1,
                open=float(opening),
                high=140.0,
                low=75.0,
                close=float(closing),
                volume=100.0,
                closed=i < 4,
                as_of_ms=watermark,
                received_ms=watermark + 15,
            )
        )
    return result


def test_export_matches_cli_orders_costs_and_chart_indices(tmp_path):
    rows = bars()
    payload = closed_csv(rows)
    source = tmp_path / "input.csv"
    source.write_bytes(payload)
    output = tmp_path / "backtest.json"
    main(
        [
            "--input",
            str(source),
            "--output",
            str(output),
            "--fast",
            "1",
            "--slow",
            "2",
            "--cash",
            "1000",
            "--units",
            "2",
            "--fee-bps",
            "100",
            "--slip-bps",
            "100",
        ]
    )
    report = chart_replay(rows, OPTIONS)
    assert report.pop("chart") == {
        "source": "binance.spot.klines",
        "symbol": "BTCUSDT",
        "interval": "1h",
        "closed_count": 4,
        "first_open_ms": rows[0].open_ms,
        "last_close_ms": rows[3].close_ms,
        "as_of_ms": rows[3].as_of_ms,
        "received_ms": rows[3].received_ms,
        "zero_volume_count": 0,
        "base_volumes": [100.0] * 4,
    }
    assert report == json.loads(output.read_bytes())
    assert report["input_sha256"] == hashlib.sha256(payload).hexdigest()
    assert report["engine"] == "backtrader" and report["mode"] == "historical_exploration"
    assert report["availability"] == "assumed_before_next_open"
    run = report["strategy"]
    buy, sell = run["orders"]
    assert (buy["side"], buy["signal"], buy["fill"]) == ("buy", 1, 2)
    assert (sell["side"], sell["signal"], sell["fill"]) == ("sell", 2, 3)
    assert buy["price"] == pytest.approx(111.1)
    assert sell["price"] == pytest.approx(128.7)
    assert run["fees"] == pytest.approx(2.222 + 2.574)
    assert run["final_value"] == pytest.approx(1030.404)
    assert report["benchmark"]["final_value"] == pytest.approx(1011.98)
    assert run["pending"] == {"signal": 3, "side": "buy"}


def test_live_changes_do_not_enter_history_until_finalization():
    rows = bars()
    frozen = chart_replay(rows[:-1], OPTIONS)
    assert chart_replay(rows, OPTIONS) == frozen
    assert closed_csv(rows) == closed_csv(rows[:-1])
    live = rows[-1]
    rows[-1] = replace(live, open=120.0, close=125.0, volume=150.0)
    assert chart_replay(rows, OPTIONS) == frozen
    rows[-1] = replace(
        rows[-1],
        closed=True,
        as_of_ms=live.close_ms + 1,
        received_ms=live.close_ms + 8,
    )
    updated = chart_replay(rows, OPTIONS)
    assert updated["strategy"]["orders"][:-1] == frozen["strategy"]["orders"]
    assert updated["strategy"]["orders"][-1]["fill"] == 4
    assert updated["strategy"]["orders"][-1]["price"] == pytest.approx(121.2)
    assert updated["strategy"]["equity"][:-1] == frozen["strategy"]["equity"]
    assert updated["input_sha256"] != frozen["input_sha256"]


@pytest.mark.parametrize(
    "start",
    [
        START,  # New York repeated hour
        datetime(2025, 3, 9, 5, tzinfo=UTC),  # New York missing hour
        datetime(2024, 12, 31, 22, tzinfo=UTC),
    ],
)
def test_utc_opening_times_map_to_exact_chart_markers(start):
    rows = bars(start)
    report = chart_replay(rows, OPTIONS)
    times = [datetime.fromisoformat(ts) for ts in report["timestamps"]]
    assert all(t.tzinfo == UTC for t in times)
    assert [int(t.timestamp()) * 1000 for t in times] == [row.open_ms for row in rows[:-1]]


def test_discontinuous_or_mixed_input_is_never_sorted_or_filled():
    a, b, c, d, live = bars()
    other = replace(b, symbol="ETHUSDT")
    longer = replace(
        live,
        interval="4h",
        close_ms=live.open_ms + 4 * HOUR - 1,
    )
    for rows in (
        [],
        [live],
        [a, c, d],
        [a, b, b, c],
        [b, a, c],
        [a, other, c],
        [a, b, c, d, longer],
        [a, b, c, live],
        [a, replace(b, closed=False, as_of_ms=b.open_ms + 10, received_ms=b.open_ms + 20), c],
    ):
        with pytest.raises(ValueError):
            closed_csv(rows)
        with pytest.raises(ValueError):
            chart_replay(rows, OPTIONS)


def test_future_receipts_or_watermarks_cannot_backdate_a_closed_row(monkeypatch):
    rows = bars()[:-1]
    last = rows[-1]
    cutoff = last.received_ms
    monkeypatch.setattr("quantos.chart.replay.time_ns", lambda: cutoff * 1_000_000)
    assert chart_replay(rows, OPTIONS)["chart"]["received_ms"] == cutoff
    for field in ("received_ms", "as_of_ms"):
        rows[-1] = replace(last, **{field: cutoff + 1})
        with pytest.raises(ValueError, match="未来"):
            closed_csv(rows)
        with pytest.raises(ValueError, match="未来"):
            chart_replay(rows, OPTIONS)


@pytest.mark.parametrize(("index", "portfolio"), [(1, "买入持有"), (2, "策略"), (3, "策略")])
def test_zero_volume_blocks_only_hypothetical_fills(index, portfolio):
    rows = bars()
    rows[0] = replace(rows[0], volume=0.0)
    report = chart_replay(rows, OPTIONS)
    assert report["chart"]["zero_volume_count"] == 1
    assert report["chart"]["base_volumes"] == [0, 100, 100, 100]
    assert report["strategy"] == replay(closed_csv(rows), OPTIONS)["strategy"]
    rows[index] = replace(rows[index], volume=0.0)
    with pytest.raises(ValueError, match=rf"{portfolio}.*第 {index + 1} 根.*成交量为零"):
        chart_replay(rows, OPTIONS)


def test_engine_errors_do_not_become_successful_chart_reports():
    with pytest.raises(ValueError, match="双均线"):
        chart_replay(bars(), replace(OPTIONS, strategy="target"))
    with pytest.raises(ValueError, match="至少"):
        chart_replay(bars()[:2], OPTIONS)
    with pytest.raises(ValueError, match="Margin"):
        chart_replay(bars(), replace(OPTIONS, cash=1))
