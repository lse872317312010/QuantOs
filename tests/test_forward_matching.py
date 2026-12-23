from bisect import bisect_left
from datetime import UTC, datetime
from random import Random

import polars as pl
import pytest

from bstocks_alpha import research
from bstocks_alpha.quote_audit import audit_directory
from bstocks_alpha.validation import MATCHED_EXIT_MS, CostModel, apply_cost_model

MAX_MS = 2**63 - 1


def quotes(times, symbols=None):
    size = len(times)
    return pl.DataFrame({
        "observed_timestamp_ms": times,
        "symbol": symbols or ["A"] * size,
        "preferred_side": ["SHORT"] * size,
        "bid": [100.0 + i for i in range(size)],
        "ask": [101.0 + i for i in range(size)],
        "mid": [100.5 + i for i in range(size)],
        "basis_bps": [5.0] * size,
    })


@pytest.mark.parametrize("chunk_size", [1, 7, 100])
def test_forward_matches_bisect_across_chunks_and_clock_boundaries(chunk_size):
    # UTC midnight and both New York daylight-saving transitions.
    instants = (
        datetime(2026, 1, 2, tzinfo=UTC),
        datetime(2026, 3, 8, 7, tzinfo=UTC),
        datetime(2026, 11, 1, 6, tzinfo=UTC),
    )
    offsets = {
        "A": [-1000, -1, 0, 1, 2100],
        "B": [-1000, 100, 101, 2000],
        "C": [-1000, 101],
        "D": [-1000],
    }
    times = {
        symbol: [int(at.timestamp()) * 1000 + dt for at in instants for dt in deltas]
        for symbol, deltas in offsets.items()
    }
    keys = [(t, symbol) for symbol, clock in times.items() for t in clock]
    Random(29).shuffle(keys)
    signals = quotes([t for t, _ in keys], [symbol for _, symbol in keys])
    fragmented = pl.concat(list(signals.iter_slices(chunk_size)), rechunk=False)
    horizons = (3, 1, 2)
    outcomes = research.forward_outcomes(fragmented, horizons_s=horizons, max_match_lag_ms=100)
    expected = []
    for t, symbol in sorted(keys):
        clock = times[symbol]
        for h in sorted(horizons):
            target = t + h * 1000
            i = bisect_left(clock, target)
            exit_ms = clock[i] if i < len(clock) and clock[i] <= target + 100 else None
            expected.append((t, symbol, h, exit_ms, None if exit_ms is None else exit_ms - target))
    assert outcomes.select(
        "observed_timestamp_ms", "symbol", "horizon_s", MATCHED_EXIT_MS, "forward_match_lag_ms",
    ).rows() == expected


def test_unsigned_clock_never_wraps_to_a_past_quote():
    signals = quotes(pl.Series([2**32 - 500, 500, 1500], dtype=pl.UInt32))
    outcomes = research.forward_outcomes(signals, horizons_s=(1,), max_match_lag_ms=0)
    assert outcomes[MATCHED_EXIT_MS].to_list() == [1500, None, None]
    assert outcomes["forward_trade_return_bps"][-1] is None


def test_forward_target_checks_all_horizons_before_matching(monkeypatch):
    signals = quotes([MAX_MS - 2000, MAX_MS - 1000])
    with monkeypatch.context() as guard:
        guard.setattr(
            pl.DataFrame, "join_asof", lambda *a, **kw: pytest.fail("joined before checking bounds")
        )
        with pytest.raises(ValueError, match="target"):
            research.forward_outcomes(signals, horizons_s=(1, 2))
    valid = research.forward_outcomes(signals, horizons_s=(1,), max_match_lag_ms=MAX_MS)
    assert valid[MATCHED_EXIT_MS].to_list() == [MAX_MS - 1000, None]


@pytest.mark.parametrize("times", [
    [1, None], [-500, 500], [0, 1000], [500.5, 1500.5], [1.0, float("inf")],
    pl.Series([500, 2**64 - 500], dtype=pl.UInt64),
])
def test_prepared_clocks_require_positive_whole_milliseconds(times):
    with pytest.raises(ValueError, match="observed_timestamp_ms"):
        research.forward_outcomes(quotes(times), horizons_s=(1,))


@pytest.mark.parametrize(("horizons", "lag"), [
    ((True,), 0), ((1.5,), 0), ((MAX_MS // 1000 + 1,), 0),
    ((1,), False), ((1,), 0.5), ((1,), MAX_MS + 1),
])
def test_empty_batch_still_requires_integer_horizons_and_tolerance(horizons, lag):
    with pytest.raises(ValueError, match="horizons_s|max_match_lag_ms"):
        research.forward_outcomes(pl.DataFrame(), horizons_s=horizons, max_match_lag_ms=lag)


def test_empty_batch_accepts_representable_limits():
    empty = research.forward_outcomes(
        pl.DataFrame(), horizons_s=(MAX_MS // 1000,), max_match_lag_ms=MAX_MS,
    )
    assert empty.is_empty()
    assert empty.schema["horizon_s"] == empty.schema[MATCHED_EXIT_MS] == pl.Int64


def test_long_horizon_keeps_actual_short_holding_time():
    horizon = 30 * 86_400  # 30 days in milliseconds exceeds the signed Int32 range.
    signals = quotes([1000, 1000 + horizon * 1000 + 25])
    labels = research.forward_outcomes(signals, horizons_s=(horizon,), max_match_lag_ms=25)
    priced = apply_cost_model(labels, CostModel(0, 0, 1))
    expected = pytest.approx(30 + 25 / 86_400_000, rel=1e-12)
    assert priced["borrow_cost_bps"].to_list() == [expected, None]


def test_forward_order_check_reads_values_even_with_false_sorted_metadata(monkeypatch):
    clock = pl.concat([pl.Series([1000, 2000]), pl.Series([1500, 2500])]).set_sorted()
    # Simulate an engine trusting the stale ascending marker and skipping the sort.
    monkeypatch.setattr(pl.DataFrame, "sort", lambda frame, *a, **kw: frame)
    with pytest.raises(ValueError, match="order"):
        research.forward_outcomes(quotes(clock), horizons_s=(1,))


def _capture(symbols):
    start = int(datetime(2026, 11, 2, 15, tzinfo=UTC).timestamp()) * 1000
    return quotes([start, start + 1000, start + 1100], symbols).with_columns(
        available_timestamp_ms=pl.col("observed_timestamp_ms"),
        book_age_ms=pl.lit(0), reference_receive_age_ms=pl.lit(0), reference_lag_ms=pl.lit(0),
        long_convergence_bps=pl.lit(-2.0), short_convergence_bps=pl.lit(8.0),
        gross_convergence_edge_bps=pl.lit(8.0),
    )


@pytest.mark.parametrize(("symbol", "other"), [("001", "1"), ("True", "true"), (" A ", "A")])
def test_csv_preserves_exact_symbol_identity_through_exit_selection(tmp_path, symbol, other):
    raw = _capture([symbol, other, symbol])
    path, target = tmp_path / "quotes.csv", tmp_path / "run"
    raw.write_csv(path)
    research.analyze_file(path, target, horizons_s=(1,), max_match_lag_ms=100)
    signals = pl.read_parquet(target / "signals.parquet")
    assert signals["symbol"].to_list() == [symbol, other, symbol]
    assert audit_directory(target)["status"] == "unique_keys"
    # The exact target belongs to another symbol. Only the later quote is eligible.
    labels = pl.read_parquet(target / "forward_outcomes.parquet")
    assert labels[MATCHED_EXIT_MS].to_list() == [raw["observed_timestamp_ms"][2], None, None]
    assert labels["forward_trade_return_bps"][0] == pytest.approx(-300.0)


@pytest.mark.parametrize("bad", [None, "", "  ", "\t\u2003"])
def test_invalid_symbol_blocks_the_batch_even_if_the_quote_would_be_filtered(tmp_path, bad):
    raw = _capture(["A", bad, "A"]).with_columns(book_age_ms=pl.Series([0, 5001, 0]))
    with pytest.raises(ValueError, match="symbol"):
        research.forward_outcomes(raw, horizons_s=(1,))
    with pytest.raises(ValueError, match="symbol"):
        research.prepare_signals(raw)
    path, target = tmp_path / "quotes.csv", tmp_path / "run"
    raw.write_csv(path)
    with pytest.raises(ValueError, match="symbol"):
        research.analyze_file(path, target, horizons_s=(1,))
    assert not target.exists()


def test_inferred_numeric_symbol_keys_cannot_be_recovered_by_casting_to_text():
    collapsed = _capture([1, 1, 1])
    with pytest.raises(ValueError, match="symbol"):
        research.prepare_signals(collapsed)
    with pytest.raises(ValueError, match="symbol"):
        research.forward_outcomes(collapsed, horizons_s=(1,))
