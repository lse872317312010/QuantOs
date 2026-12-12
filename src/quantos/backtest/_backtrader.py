"""Only this module depends on Backtrader. No live feeds or external broker."""

import backtrader as bt

from .replay import Bar, Settings

ENGINE_VERSION = bt.__version__


class _Bars(bt.feed.DataBase):
    def start(self):
        super().start()
        self.rows = iter(self.p.dataname)

    def _load(self):
        row = next(self.rows, None)
        if row is None:
            return False
        self.lines.datetime[0] = bt.date2num(row.timestamp)
        self.lines.open[0], self.lines.high[0] = row.open, row.high
        self.lines.low[0], self.lines.close[0] = row.low, row.close
        return True


class _LongOnly(bt.Strategy):
    params = (("settings", None), ("rule", ""))

    def __init__(self):
        self.equity = []
        self.orders = []
        self.pending = None
        if self.p.rule == "sma":
            self.fast = bt.ind.SMA(self.data.close, period=self.p.settings.fast)
            self.slow = bt.ind.SMA(self.data.close, period=self.p.settings.slow)

    def prenext(self):
        self.equity.append(self.broker.getvalue())

    def next(self):
        self.equity.append(self.broker.getvalue())
        index = len(self.data) - 1
        if self.p.rule == "sma":
            long = self.fast[0] > self.slow[0]
        elif self.p.rule == "target":
            long = bool(self.data.p.dataname[index].target)
        else:
            long = True
        if long != bool(self.position):
            side = "buy" if long else "sell"
            self.pending = {"signal": index, "side": side}
            self.order_target_size(target=self.p.settings.units if long else 0)

    def notify_order(self, order):
        if order.status in (order.Submitted, order.Accepted):
            return
        index = len(self.data) - 1
        if order.status != order.Completed:
            raise ValueError(
                f"{self.p.rule} 第 {index + 1} 根未成交（{order.getstatusname()}），"
                "请检查资金、数量和费用"
            )
        if self.pending is None or self.pending["signal"] + 1 != index:
            raise RuntimeError("成交未落在下一根开盘")
        self.orders.append(
            {
                **self.pending,
                "fill": index,
                "price": order.executed.price,
                "units": abs(order.executed.size),
                "fee": order.executed.comm,
                "cash": self.broker.getcash(),
            }
        )
        self.pending = None


def simulate(bars: list[Bar], settings: Settings, rule: str) -> dict:
    engine = bt.Cerebro(stdstats=False, maxcpus=1)
    engine.adddata(_Bars(dataname=bars, timeframe=bt.TimeFrame.Ticks), name="ohlc")
    engine.broker.setcash(settings.cash)
    engine.broker.setcommission(commission=settings.fee_bps / 10000, percabs=True)
    # A fill at the open must not depend on the yet-unknown bar high or low.
    engine.broker.set_slippage_perc(
        settings.slip_bps / 10000, slip_open=True, slip_match=True, slip_out=True
    )
    engine.addstrategy(_LongOnly, settings=settings, rule=rule)
    engine.addanalyzer(bt.analyzers.DrawDown, _name="dd")
    (run,) = engine.run()
    value = run.equity[-1]
    return {
        "rule": rule,
        "equity": run.equity,
        "orders": run.orders,
        "pending": run.pending,
        "cash": engine.broker.getcash(),
        "position": run.position.size,
        "final_value": value,
        "return_pct": (value / settings.cash - 1) * 100,
        "max_drawdown_pct": run.analyzers.dd.get_analysis().max.drawdown,
        "fees": sum(order["fee"] for order in run.orders),
    }
