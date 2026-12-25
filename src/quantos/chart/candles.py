"""UTC spot candle contract shared by the chart, feed adapter and offline replay."""

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise

PERIODS_MS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}


def check_symbol(symbol: str) -> str:
    if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9]{1,20}USDT", symbol):
        raise ValueError("请输入以 USDT 结尾的现货交易对，例如 BTCUSDT")
    return symbol


def check_interval(interval: str) -> str:
    if not isinstance(interval, str) or interval not in PERIODS_MS:
        raise ValueError("请选择支持的 K 线周期")
    return interval


@dataclass(frozen=True, slots=True, kw_only=True)
class Candle:
    symbol: str
    interval: str
    open_ms: int
    close_ms: int  # inclusive, Binance UTC boundary
    open: float
    high: float
    low: float
    close: float
    volume: float  # cumulative base-asset volume, never a delta
    closed: bool
    as_of_ms: int  # server cutoff for history or exchange event time for a stream update
    received_ms: int  # local wall clock, independent of the exchange clock

    def __post_init__(self) -> None:
        check_symbol(self.symbol)
        period = PERIODS_MS[check_interval(self.interval)]
        for stamp in (self.open_ms, self.close_ms, self.as_of_ms, self.received_ms):
            if type(stamp) is not int or not 0 <= stamp <= 253402300799999:
                raise ValueError("行情时间须为有效的 UTC 毫秒数")
        if self.open_ms % period or self.close_ms != self.open_ms + period - 1:
            raise ValueError("K 线时间与 UTC 周期不符")
        if type(self.closed) is not bool or self.as_of_ms < self.open_ms:
            raise ValueError("K 线状态或交易所时间无效")
        if self.closed and self.as_of_ms < self.close_ms:
            raise ValueError("K 线尚未到收盘时间")
        if not self.closed and self.as_of_ms > self.close_ms:
            raise ValueError("未收盘 K 线的时间已超出该周期")
        for value in (self.open, self.high, self.low, self.close, self.volume):
            if type(value) not in (float, int) or not math.isfinite(value):
                raise ValueError("行情数值必须有限")
        if not (0 < self.low <= self.open <= self.high and self.low <= self.close <= self.high):
            raise ValueError("K 线高低价或开收盘价无效")
        if self.volume < 0:
            raise ValueError("K 线成交量不能为负")


def check_series(candles: Sequence[Candle]) -> None:
    """Never infer a missing bar or silently replace a final with provisional data."""
    if not candles:
        raise ValueError("没有可用的 K 线")
    for prev, curr in pairwise(candles):
        if prev.symbol != curr.symbol or prev.interval != curr.interval:
            raise ValueError("K 线交易对或周期不一致")
        if curr.open_ms != prev.close_ms + 1:
            raise ValueError("K 线时间不连续或重复")
        if not prev.closed:
            raise ValueError("仅最后一根 K 线可以未收盘")
