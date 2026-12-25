"""A bounded in-memory view. Only an exchange final can seal a live bar."""

from secrets import token_urlsafe

from .candles import PERIODS_MS, Candle, check_series

HISTORY = 300


def _prices(bar: Candle) -> tuple[float, ...]:
    return bar.open, bar.high, bar.low, bar.close, bar.volume


def _point(bar: Candle) -> dict:
    return {
        "time": bar.open_ms // 1000,
        "open": bar.open,
        "high": bar.high,
        "low": bar.low,
        "close": bar.close,
        "volume": bar.volume,
        "closed": bar.closed,
        "as_of_ms": bar.as_of_ms,
        "received_ms": bar.received_ms,
    }


class Window:
    """A revision identifies the closed prefix used for replay, not live ticks."""

    def __init__(self, symbol: str, interval: str, history: list[Candle]):
        check_series(history)
        self.symbol = symbol
        self.interval = interval
        self._match(history[0])
        self.rows = history[-HISTORY:]
        self.revision = token_urlsafe(18)

    def _match(self, bar: Candle) -> None:
        if (bar.symbol, bar.interval) != (self.symbol, self.interval):
            raise ValueError("K 线交易对或周期不一致")

    @property
    def wait_ms(self) -> int:
        """A quiet instrument may publish nothing until the next UTC candle final."""
        last = self.rows[-1]
        due = last.close_ms + 1 + (PERIODS_MS[last.interval] if last.closed else 0)
        # A delayed packet cannot buy another full interval for an overdue final.
        return max(0, due + 15_000 - max(last.as_of_ms, last.received_ms))

    def _event(self, kind: str, **data) -> dict:
        return {
            "kind": kind,
            "symbol": self.symbol,
            "interval": self.interval,
            "id": self.revision,
            "wait_ms": self.wait_ms,
            **data,
        }

    def snapshot(self) -> dict:
        return self._event("snapshot", bars=[_point(c) for c in self.rows])

    def apply(self, bar: Candle) -> dict | None:
        self._match(bar)
        last = self.rows[-1]
        if bar.open_ms < last.open_ms or last.closed and bar.open_ms == last.open_ms:
            if bar.closed:
                prior = next((r for r in self.rows if r.open_ms == bar.open_ms), None)
                if prior and bar.as_of_ms >= prior.as_of_ms and _prices(prior) != _prices(bar):
                    raise ValueError("已收盘 K 线出现修订，需重新获取历史")
            return None
        if bar.open_ms == last.open_ms:
            if bar.as_of_ms < last.as_of_ms:
                return None  # late notification, never rewind the displayed candle
            if not bar.closed and bar.as_of_ms == last.as_of_ms:
                if _prices(last) != _prices(bar):
                    raise ValueError("同一时刻的 K 线有冲突，需重新获取历史")
                return None
            # Updates contain cumulative totals. Never add one tick's volume to the next.
            # The first trade can replace the provisional prices of a zero-volume bar.
            if bar.volume < last.volume or (
                last.volume > 0
                and (bar.open != last.open or bar.high < last.high or bar.low > last.low)
            ):
                raise ValueError("K 线累计值不一致，需重新获取历史")
            self.rows[-1] = bar
        else:
            check_series((last, bar))  # missing final or a gap requires a new REST snapshot
            self.rows.append(bar)
        if bar.closed:
            self.revision = token_urlsafe(18)
            if len(self.rows) > HISTORY:
                self.rows.pop(0)
        return self._event("update", bar=_point(bar), first=self.rows[0].open_ms // 1000)
