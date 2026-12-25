"""Validate rolling updates independently of transport and rendering."""

from dataclasses import replace

import pytest

from quantos.chart.candles import PERIODS_MS, Candle
from quantos.chart.window import HISTORY, Window


def candle(i=0, *, final=True, volume=2.5, interval="1m"):
    span = PERIODS_MS[interval]
    start = span * i
    event = start + (span if final else 50)
    return Candle(
        symbol="BTCUSDT",
        interval=interval,
        open_ms=start,
        close_ms=start + span - 1,
        open=100,
        high=110,
        low=90,
        close=106,
        volume=volume,
        closed=final,
        as_of_ms=event,
        received_ms=event + 25,
    )


@pytest.mark.parametrize("interval", PERIODS_MS)
def test_utc_keys_live_totals_and_finality(interval):
    old = candle(1, interval=interval)
    current = candle(2, final=False, interval=interval)
    view = Window("BTCUSDT", interval, [old, current])
    original = view.snapshot()
    span = PERIODS_MS[interval]
    assert original["wait_ms"] == span - 75 + 15_000
    assert [r["time"] for r in original["bars"]] == [old.open_ms // 1000, current.open_ms // 1000]
    more = replace(
        current,
        high=113,
        close=111,
        volume=7,
        as_of_ms=current.as_of_ms + 1,
        received_ms=current.received_ms + 1,
    )
    tick = view.apply(more)
    assert tick["wait_ms"] == original["wait_ms"] - 1
    assert view.apply(more) is None
    with pytest.raises(ValueError, match="冲突"):
        view.apply(replace(more, close=109))
    with pytest.raises(ValueError, match="超出该周期"):
        replace(more, as_of_ms=more.close_ms + 1)
    assert tick["id"] == original["id"]
    assert tick["bar"]["volume"] == 7 and tick["bar"]["high"] == 113
    assert view.apply(current) is None
    assert view.rows == [old, more]
    final = replace(more, closed=True, as_of_ms=more.close_ms, received_ms=more.close_ms + 1)
    seal = view.apply(final)
    assert seal["wait_ms"] == span + 15_000
    assert seal["id"] != tick["id"] and seal["bar"]["closed"] and len(view.rows) == 2
    assert view.apply(final) is None and view.apply(more) is None
    next_tick = view.apply(candle(3, final=False, interval=interval))
    assert next_tick["wait_ms"] == original["wait_ms"]
    assert next_tick["id"] == seal["id"] and len(view.rows) == 3


def test_final_deadline_accounts_for_late_delivery():
    current = candle(2, final=False)
    due = current.close_ms + 1 + 15_000
    for received in (current.as_of_ms, current.as_of_ms + 45_000, due, due + 60_000):
        view = Window("BTCUSDT", "1m", [replace(current, received_ms=received)])
        assert view.wait_ms == max(0, due - received)


def test_window_tracks_closed_prefix_and_cannot_rewrite_prior_final():
    history = [candle(i) for i in range(HISTORY)]
    view = Window("BTCUSDT", "1m", history)
    last_id = view.revision
    view.apply(candle(HISTORY, final=False))
    assert len(view.rows) == HISTORY + 1 and view.revision == last_id
    prior = history[-1]
    assert view.apply(prior) is None
    with pytest.raises(ValueError, match="修订"):
        view.apply(replace(prior, close=101, as_of_ms=prior.as_of_ms + 3000))
    assert view.revision == last_id and view.rows[:-1] == history
    final = view.apply(candle(HISTORY))
    assert final["first"] == 60 and len(view.rows) == HISTORY and final["id"] != last_id
    assert view.rows == history[1:] + [candle(HISTORY)]


def test_late_first_trade_can_replace_flat_bar_but_cannot_drop_volume():
    empty = replace(candle(2, final=False, volume=0), high=100, low=100, close=100)
    view = Window("BTCUSDT", "1m", [empty])
    first = replace(empty, open=110, high=110, low=110, close=110, volume=1, as_of_ms=120_100)
    assert view.apply(first)["bar"]["open"] == 110
    for change in [{"volume": 0.9}, {"high": 111, "open": 111}, {"symbol": "ETHUSDT"}]:
        with pytest.raises(ValueError):
            view.apply(replace(first, as_of_ms=first.as_of_ms + 1, **change))
    assert view.rows == [first]


def test_gaps_or_unconfirmed_rollovers_require_history_resync():
    base = candle(4, final=False)
    view = Window("BTCUSDT", "1m", [base])
    for update in [candle(6), candle(5), candle(5, final=False), candle(1, interval="1h")]:
        with pytest.raises(ValueError):
            view.apply(update)
        assert view.rows == [base]
    with pytest.raises(ValueError):
        Window("ETHUSDT", "1m", [base])


@pytest.mark.parametrize(
    "change",
    [
        {"open_ms": 1},
        {"open_ms": True},
        {"close_ms": 60000},
        {"received_ms": -1},
        {"interval": "1M"},
        {"symbol": "BTCUSDT/USDT"},
        {"symbol": "BTCUSDT\n"},
        {"closed": 1},
        {"volume": -0.01},
        {"volume": True},
        {"volume": float("inf")},
        {"open": 0},
        {"low": -1},
        {"close": float("nan")},
        {"high": 99},
        {"as_of_ms": 58000},
    ],
)
def test_invalid_bars_never_reach_a_chart(change):
    with pytest.raises(ValueError):
        replace(candle(), **change)
