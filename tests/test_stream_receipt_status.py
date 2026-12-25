"""A confirmed subscription and a nonempty CSV do not establish fresh reception."""

import asyncio
import csv
import json
import sys
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bstocks_alpha import streaming
from bstocks_alpha.universe import BStockInstrument

FIRST = BStockInstrument("AAABUSDT", "AAAB", "USDT", "TRADING", 1)
SECOND = BStockInstrument("BBBBUSDT", "BBBB", "USDT", "TRADING", 2)


def _book(product=FIRST, key=1):
    return SimpleNamespace(s=product.symbol, b="99", a="101", u=key)


def _reference(product, ms, price="100"):
    return SimpleNamespace(s=product.symbol, t=ms, r=price)


def _sample(state, previous, us):
    instant = streaming.EPOCH + timedelta(microseconds=us)
    rows = state.observations([FIRST], observed=instant)
    return state.receipt(previous, instant, written=bool(rows))


def test_sample_reports_cumulative_accepted_and_written_counts_through_reference_gap(capsys):
    state = streaming.LiveBasisState()
    latest = streaming.StreamReceipt(FIRST.symbol)
    assert latest.state == "NO_SAMPLE"
    latest = _sample(state, latest, 999_999)
    assert latest.state == "MISSING_BOTH"
    state.on_book(_book(), 1000)
    latest = _sample(state, latest, 1_000_000)
    assert latest.state == "MISSING_REFERENCE"
    assert latest.book_age_us == 0 and latest.reference_lag_us is None
    state.on_reference(_reference(FIRST, 1000), 1010)
    state.on_reference(_reference(SECOND, 1200), 1200, expected_symbol=FIRST.symbol)
    state.on_book(_book(), 1200)
    state.report_quality()
    assert '"duplicate":1' in capsys.readouterr().out
    latest = _sample(state, latest, 4_000_000)
    assert latest.state == "FRESH" and latest.written
    assert (latest.book_accepted, latest.reference_accepted) == (1, 1)
    assert (latest.book_age_us, latest.reference_lag_us) == (3_000_000, 3_000_000)
    assert latest.reference_receive_age_us == 2_990_000
    latest = _sample(state, latest, 4_000_001)
    assert latest.state == "STALE" and latest.written
    assert (latest.rows_written, latest.fresh_rows) == (2, 1)
    assert (latest.book_accepted, latest.reference_accepted) == (1, 1)
    state.on_reference(_reference(FIRST, 4001, None), 4002)
    latest = _sample(state, latest, 4_003_000)
    assert latest.state == "REFERENCE_UNAVAILABLE" and not latest.written
    assert latest.reference_accepted == latest.fresh_rows == 1
    state.on_book(_book(key=2), 4004)
    state.on_reference(_reference(FIRST, 4004), 4004)
    latest = _sample(state, latest, 4_004_123)
    assert latest.state == "FRESH" and latest.book_age_us == 123
    assert (latest.rows_written, latest.fresh_rows) == (3, 2)
    assert (latest.book_accepted, latest.reference_accepted) == (2, 2)
    latest = _sample(state, latest, 4_004_122)
    assert latest.state == "CLOCK_ROLLBACK" and not latest.written
    assert (latest.rows_written, latest.fresh_rows) == (3, 2)


@pytest.mark.parametrize("old_side", ["book", "reference"])
def test_one_old_leg_downgrades_pair_even_with_recent_reference_receipt(old_side):
    state = streaming.LiveBasisState()
    state.on_book(_book(), 1000 if old_side == "book" else 4000)
    state.on_reference(_reference(FIRST, 1000 if old_side == "reference" else 4000), 4000)
    latest = _sample(state, streaming.StreamReceipt(FIRST.symbol), 4_000_001)
    assert latest.reference_receive_age_us == 1
    assert latest.state == "STALE" and latest.written and latest.fresh_rows == 0
    assert sorted([latest.book_age_us, latest.reference_lag_us]) == [1, 3_000_001]


def _install(monkeypatch, scenario):
    """Drive the real sampler and CSV writer with a two-instrument SDK substitute."""
    callbacks = {}
    products = [FIRST, SECOND]
    connection = SimpleNamespace(connections=[SimpleNamespace(id="local")])
    connection.on_connection = lambda event, cb, _: cb() if event == "open" else None

    def route(feed):
        async def subscribe(symbol):
            return SimpleNamespace(on=lambda _, cb: callbacks.update({f"{symbol}@{feed}": cb}))
        return subscribe

    async def listing():
        now = time.time_ns() // 1_000_000
        for item in products:
            symbol = item.symbol.lower()
            if scenario == "silent" or (scenario in {"split", "partial"} and item == SECOND):
                continue
            callbacks[f"{symbol}@bookTicker"](_book(item))
            if scenario == "split":
                callbacks[f"{SECOND.symbol.lower()}@referencePrice"](_reference(SECOND, now))
            else:
                age = 5000 if scenario == "stale" and item == FIRST else 0
                callbacks[f"{symbol}@referencePrice"](_reference(item, now - age))
        return {"result": list(callbacks)}

    connection.book_ticker = route("bookTicker")
    connection.reference_price = route("referencePrice")
    connection.list_subscribe = listing
    streams = SimpleNamespace(create_connection=AsyncMock(return_value=connection),
                              close_connection=AsyncMock())
    monkeypatch.setattr(streaming, "Spot", lambda **_: SimpleNamespace(websocket_streams=streams))
    monkeypatch.setattr(streaming, "public_spot_client", lambda **_: None)
    monkeypatch.setattr(streaming, "discover_bstocks", lambda **_: products)
    monkeypatch.setattr(streaming.asyncio, "sleep", AsyncMock())
    return streams


@pytest.mark.parametrize("scenario,strict,exit_code,states", [
    ("silent", False, 3, ["MISSING_BOTH", "MISSING_BOTH"]),
    ("split", True, 3, ["MISSING_REFERENCE", "MISSING_BOOK"]),
    ("partial", True, 3, ["FRESH", "MISSING_BOTH"]),
    ("stale", True, 4, ["STALE", "FRESH"]),
    ("stale", False, 0, ["STALE", "FRESH"]),
    ("both", True, 0, ["FRESH", "FRESH"]),
])
def test_cli_result_requires_pairs_for_each_symbol_in_this_run(
    scenario, strict, exit_code, states, tmp_path, monkeypatch, capsys,
):
    target = tmp_path / "samples.csv"
    if scenario == "silent":
        target.write_bytes(b"old data\n")
    args = ["bstocks-stream", "--duration-seconds", "0.02", "--csv", str(target)]
    if strict:
        args.append("--check-receipts")
    monkeypatch.setattr(sys, "argv", args)
    streams = _install(monkeypatch, scenario)
    if exit_code:
        with pytest.raises(SystemExit) as exc:
            streaming.main()
        assert exc.value.code == exit_code
    else:
        streaming.main()
    streams.close_connection.assert_awaited_once_with(close_session=True)
    lines = capsys.readouterr().out.splitlines()

    def records(label):
        return [json.loads(s.split("=", 1)[1]) for s in lines if s.startswith(label + "=")]

    results = records("ws_result")
    assert [r["symbol"] for r in results] == [FIRST.symbol, SECOND.symbol]
    assert [r["state"] for r in results] == states
    assert records("ws_receipt") == (results if strict else [])
    if scenario == "partial":
        assert [r["rows_written"] for r in results] == [1, 0]
        with target.open(newline="") as f:
            assert [row["symbol"] for row in csv.DictReader(f)] == [FIRST.symbol]
    elif exit_code == 3:
        assert all(not r["written"] and r["rows_written"] == 0 for r in results)
        if scenario == "silent":
            assert target.read_bytes() == b"old data\n"
        else:
            assert not target.exists()
            assert [(r["book_accepted"], r["reference_accepted"]) for r in results] == [
                (1, 0), (0, 1),
            ]
    else:
        with target.open(newline="") as f:
            rows = list(csv.DictReader(f))
        for result, row in zip(results, rows, strict=True):
            assert result["observed_at_utc"] == row["observed_at_utc"]
            assert result["symbol"] == row["symbol"]
            assert result["written"] and result["rows_written"] == 1
            assert result["fresh_rows"] == int(result["state"] == "FRESH")
            assert result["book_accepted"] == result["reference_accepted"] == 1


@pytest.mark.parametrize("failure", ["append", "short", "cleanup"])
def test_failed_write_or_cleanup_has_no_success_result(failure, tmp_path, monkeypatch, capsys):
    streams = _install(monkeypatch, "both")
    monkeypatch.setattr(sys, "argv", [
        "bstocks-stream", "--duration-seconds", "0.02", "--check-receipts",
        "--csv", str(tmp_path / "samples.csv"),
    ])
    if failure == "cleanup":
        streams.close_connection.side_effect = OSError()
    elif failure == "short":
        monkeypatch.setattr(streaming, "append_snapshot_csv", lambda *args: 1)
    else:
        def fail(*_):
            raise OSError()
        monkeypatch.setattr(streaming, "append_snapshot_csv", fail)
    with pytest.raises(OSError):
        streaming.main()
    output = capsys.readouterr().out
    assert "ws_result=" not in output
    assert ("ws_receipt=" in output) == (failure == "cleanup")
    streams.close_connection.assert_awaited_once_with(close_session=True)


def test_sub_resolution_duration_never_passes_on_subscriptions_alone(monkeypatch, tmp_path, capsys):
    _install(monkeypatch, "both")
    target = tmp_path / "never.csv"
    monkeypatch.setattr(sys, "argv", [
        "bstocks-stream", "--duration-seconds", "1e-300", "--csv", str(target),
    ])
    with pytest.raises(SystemExit) as exc:
        streaming.main()
    assert exc.value.code == 3
    assert not target.exists()
    assert capsys.readouterr().out.count('"state":"NO_SAMPLE"') == 2


def test_repeated_symbols_option_cannot_silently_drop_an_instrument(monkeypatch, capsys):
    def unexpected(**kwargs):
        pytest.fail("must stop before discovery")

    monkeypatch.setattr(streaming, "public_spot_client", unexpected)
    monkeypatch.setattr(sys, "argv", [
        "bstocks-stream", "--symbols", FIRST.symbol, "--symbols", SECOND.symbol, "--check-receipts",
    ])
    with pytest.raises(SystemExit) as exc:
        streaming.main()
    assert exc.value.code == 2
    assert "--symbols" in capsys.readouterr().err


@pytest.mark.parametrize("duration,period,cost,wake_offsets,expected", [
    (300, 1, 0.004, [], list(range(1, 301))),
    (3.25, 1, 0.125, [], [1, 2, 3, 3.25]),
    (6, 1, 1.25, [], [1, 3, 5]),  # Overruns skip slots, with no burst of invented samples.
    (5, 1, 0, [1.25], [2.25, 3, 4, 5]),  # Record the actual late wake.
    (5.25, 1, 0, [2], [3, 4, 5, 5.25]),  # Wake on a later slot, consume it just once.
    (5.25, 1, 2, [], [1, 3, 5]),  # A write finishing on a later slot can sample it.
    (3, 1, 0, [-0.01], [1, 2, 3]),  # An early timer must wait out the remainder.
    (0.3, 0.1, 0, [], [0.1, 0.2, 0.3]),
    (0.35, 0.1, 0.2, [], [0.1, 0.3]),  # Finishing at 0.1 + 0.2 still hits slot 3.
    (2.1, 0.7, 0, [], [0.7, 1.4, 2.1]),
    (0.125, 1, 0, [], [0.125]),
])
def test_sampler_uses_elapsed_time_and_never_backdates_quotes(
    tmp_path, monkeypatch, duration, period, cost, wake_offsets, expected,
):
    """Simulate timer jitter and disk latency while writing the actual two-symbol CSV."""
    streams = _install(monkeypatch, "both")
    offsets = iter(wake_offsets)
    elapsed = 0.0
    waits = 0

    class Timer:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        def get_running_loop(self):
            return SimpleNamespace(
                time=lambda: elapsed, create_future=asyncio.get_running_loop().create_future,
            )

        async def wait(self, pending, **options):
            nonlocal elapsed, waits
            if "timeout" not in options:  # Normal subscription startup.
                return await asyncio.wait(pending, **options)
            waits += 1
            assert waits <= len(expected) + 2
            elapsed += options["timeout"] + next(offsets, 0)
            return set(), set(pending)

    append = streaming.append_snapshot_csv

    def slow_write(rows, path):
        nonlocal elapsed
        count = append(rows, path)
        elapsed += cost
        return count

    clock = SimpleNamespace(now=lambda _: streaming.EPOCH + timedelta(seconds=elapsed))
    monkeypatch.setattr(streaming, "asyncio", Timer())
    monkeypatch.setattr(streaming, "datetime", clock)
    monkeypatch.setattr(streaming.time, "time_ns", lambda: int(elapsed * 1e9))
    monkeypatch.setattr(streaming, "append_snapshot_csv", slow_write)
    target = tmp_path / "paced.csv"
    reports = asyncio.run(streaming.collect_stream(
        csv_path=str(target), duration_seconds=duration, sample_seconds=period,
    ))
    with target.open(newline="") as f:
        rows = list(csv.DictReader(f))
    for item in reports:
        matching = [row for row in rows if row["symbol"] == item.symbol]
        assert [row["observed_at_utc"] for row in matching] == [
            (streaming.EPOCH + timedelta(seconds=t)).isoformat() for t in expected
        ]
        assert [int(row["book_age_ms"]) for row in matching] == [round(t * 1000) for t in expected]
        assert item.rows_written == len(expected)
        assert item.book_accepted == item.reference_accepted == 1
    streams.close_connection.assert_awaited_once_with(close_session=True)
