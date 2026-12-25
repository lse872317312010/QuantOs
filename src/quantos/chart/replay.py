"""Replay one validated chart snapshot through the existing offline Backtrader adapter."""

import csv
import io
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from time import time_ns

from quantos.backtest import Settings, replay
from quantos.backtest.replay import MAX_ROWS, PRICES

from .candles import Candle, check_series


def _closed(candles: Sequence[Candle]) -> tuple[Candle, ...]:
    rows = tuple(candles)
    check_series(rows)
    bars = rows if rows[-1].closed else rows[:-1]
    if not bars:
        raise ValueError("尚无已收盘的 K 线")
    if len(bars) > MAX_ROWS:
        raise ValueError(f"最多支持 {MAX_ROWS} 根已收盘 K 线")
    now_ms = time_ns() // 1_000_000
    if any(max(bar.close_ms, bar.as_of_ms, bar.received_ms) > now_ms for bar in bars):
        raise ValueError("已收盘 K 线存在未来时间，请检查时钟和数据源")
    return bars


def _csv(bars: Sequence[Candle]) -> bytes:
    # The engine assumes historical OHLC was known before the next open. A later
    # retrieval time is not a historical available_at, even for a completed bar.
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(("timestamp", *PRICES))
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    for bar in bars:
        opened = epoch + timedelta(milliseconds=bar.open_ms)
        writer.writerow((opened.isoformat(), bar.open, bar.high, bar.low, bar.close))
    return out.getvalue().encode()


def closed_csv(candles: Sequence[Candle]) -> bytes:
    """Export the exact OHLC input for quantos-backtest. Volume checks are chart-only."""
    return _csv(_closed(candles))


def chart_replay(candles: Sequence[Candle], settings: Settings) -> dict:
    """Keep signal and fill indices aligned with the chart's UTC opening times."""
    if settings.strategy != "sma":
        raise ValueError("图表回测仅支持双均线策略")
    bars = _closed(candles)
    report = replay(_csv(bars), settings)
    # Zero-volume bars are part of the time series. Do not drop them or present
    # a simulated next-open fill on one as a successful comparison.
    for key, label in (("strategy", "策略"), ("benchmark", "买入持有")):
        for order in report[key]["orders"]:
            index = order["fill"]
            if bars[index].volume == 0:
                raise ValueError(
                    f"{label}在第 {index + 1} 根 K 线的模拟成交无效，"
                    "该根成交量为零，请切换标的或周期"
                )
    report["chart"] = {
        "source": "binance.spot.klines",
        "symbol": bars[0].symbol,
        "interval": bars[0].interval,
        "closed_count": len(bars),
        "first_open_ms": bars[0].open_ms,
        "last_close_ms": bars[-1].close_ms,
        "as_of_ms": max(bar.as_of_ms for bar in bars),
        "received_ms": max(bar.received_ms for bar in bars),
        "zero_volume_count": sum(bar.volume == 0 for bar in bars),
        "base_volumes": [bar.volume for bar in bars],
    }
    return report
