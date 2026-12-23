import json
from datetime import UTC, datetime

import polars as pl
import pytest

from bstocks_alpha.research import analyze_file, forward_outcomes, prepare_signals

T0 = int(datetime(2026, 7, 2, 14, 0, tzinfo=UTC).timestamp() * 1000)


def observation(offset_ms, **overrides):
    timestamp = T0 + offset_ms
    return {
        "symbol": "SYNTH", "observed_timestamp_ms": timestamp, "available_timestamp_ms": timestamp,
        "bid": 100.0, "ask": 101.0, "mid": 100.5, "basis_bps": -5.0,
        "long_convergence_bps": 8.0, "short_convergence_bps": -2.0,
        "gross_convergence_edge_bps": 8.0, "book_age_ms": 0, "reference_receive_age_ms": 0,
        "reference_lag_ms": 0, **overrides,
    }


def test_prepare_signals_requires_all_quote_and_edge_values_to_be_finite():
    columns = ["bid", "ask", "mid", "basis_bps", "long_convergence_bps",
               "short_convergence_bps", "gross_convergence_edge_bps"]
    rows = [observation(0, gross_convergence_edge_bps=0.0)]
    for column in columns:
        for value in (None, float("nan"), float("inf"), float("-inf")):
            rows.append(observation(len(rows), **{column: value}))

    signals = prepare_signals(pl.DataFrame(rows))
    assert signals["observed_timestamp_ms"].to_list() == [T0]
    assert signals["edge_bucket"].to_list() == ["<=0"]
    assert signals["basis_bps"].item() == -5.0


def test_analysis_uses_the_next_valid_exit_within_tolerance(tmp_path):
    source, output = tmp_path / "capture.csv", tmp_path / "run"
    rows = [
        observation(0),
        observation(1000, bid=float("inf"), ask=float("inf"), mid=float("inf")),
        observation(1050, gross_convergence_edge_bps=float("nan")),
        observation(1100, bid=103.0, ask=104.0, mid=103.5),
    ]
    pl.DataFrame(rows).write_csv(source)
    analyze_file(source, output, horizons_s=(1,), max_match_lag_ms=200)
    retained = pl.read_parquet(output / "signals.parquet")
    assert retained["observed_timestamp_ms"].to_list() == [T0, T0 + 1100]
    labels = pl.read_parquet(output / "forward_outcomes.parquet")
    assert labels["forward_match_lag_ms"].to_list() == [100, None]
    assert labels["forward_trade_return_bps"].to_list() == [
        pytest.approx((103 / 101 - 1) * 10_000), None,
    ]


def test_all_missing_csv_edge_produces_no_research_output(tmp_path):
    path, target = tmp_path / "blank.csv", tmp_path / "result"
    pl.DataFrame([observation(0, gross_convergence_edge_bps=None)]).write_csv(path)
    with pytest.raises(ValueError, match="No usable observations"):
        analyze_file(path, target)
    assert not target.exists()


def test_prepared_signals_reject_an_invalid_exit_before_matching():
    signals = prepare_signals(pl.DataFrame([observation(0), observation(1000)]))
    broken = signals.with_columns(pl.Series("ask", [101.0, float("nan")]))
    with pytest.raises(ValueError, match="finite"):
        forward_outcomes(broken, horizons_s=(1,))


def test_overflow_from_finite_prices_keeps_match_but_leaves_return_unscored():
    signals = prepare_signals(pl.DataFrame([
        observation(0, bid=1e-300, ask=1e-300, mid=1e-300),
        observation(1000, bid=1e300, ask=1e300, mid=1e300),
    ]))
    first = forward_outcomes(signals, horizons_s=(1,), max_match_lag_ms=0).row(0, named=True)
    assert first["forward_match_lag_ms"] == 0
    assert first["forward_trade_return_bps"] is None
    assert first["forward_mid_return_bps"] is None
    assert first["basis_convergence_bps"] == 0.0


def test_research_rejects_conflicting_pair_clocks_before_matching():
    rows = [
        observation(0, reference_timestamp_ms=T0),
        observation(1000, reference_timestamp_ms=T0 + 1001),
        observation(1020, reference_timestamp_ms=T0 + 1000),
        observation(1040, reference_timestamp_ms=None),
        observation(1100, reference_timestamp_ms=T0 + 1090, reference_lag_ms=10),
    ]
    signals = prepare_signals(pl.DataFrame(rows))
    assert signals["observed_timestamp_ms"].to_list() == [T0, T0 + 1100]
    for tolerance, expected in [(99, None), (100, 100)]:
        result = forward_outcomes(signals, horizons_s=(1,), max_match_lag_ms=tolerance)
        assert result["forward_match_lag_ms"].to_list() == [expected, None]


def test_csv_clock_inference_cannot_make_late_exits_eligible(tmp_path):
    source, target = tmp_path / "capture.csv", tmp_path / "run"
    rows = []
    for delay, suffix in [(0, ""), (1000, ".4"), (1020, ".0000000000001"), (1100, ".00")]:
        rows.append(observation(
            delay, available_timestamp_ms=f"{T0 + delay}{suffix}", book_update_id=42,
        ))
    pl.DataFrame(rows).write_csv(source)
    analyze_file(source, target, horizons_s=(1,), max_match_lag_ms=100)
    saved = pl.read_parquet(target / "signals.parquet")
    assert saved["available_timestamp_ms"].to_list() == [T0, T0 + 1100]
    outcomes = pl.read_parquet(target / "forward_outcomes.parquet")
    assert outcomes["forward_match_lag_ms"].to_list() == [100, None]
    config = json.loads((target / "analysis_config.json").read_text())
    assert config["unverified_or_late_observations"] == 2
    assert config["usable_observations"] == 2


@pytest.mark.parametrize("field", [
    "observed_timestamp_ms", "reference_timestamp_ms", "reference_lag_ms", "available_timestamp_ms",
])
def test_invalid_explicit_clock_never_falls_back_to_stream_id(tmp_path, field):
    source, target = tmp_path / "capture.csv", tmp_path / "run"
    row = observation(0, reference_timestamp_ms=T0, book_update_id=42)
    row[field] = f"{row[field]}.0000000000001"
    pl.DataFrame([row]).write_csv(source)
    with pytest.raises(ValueError, match="No usable observations"):
        analyze_file(source, target)
    assert not target.exists()


def test_only_an_exact_empty_csv_receipt_can_be_recovered_with_a_stream_id(tmp_path):
    source, target = tmp_path / "capture.csv", tmp_path / "run"
    samples = pl.DataFrame([
        observation(i, book_update_id=42, available_timestamp_ms=text)
        for i, text in enumerate(("", " ", "\t", "null", "nan", "N/A", f"{T0}.0000000001"))
    ])
    # An explicit empty string in memory is still invalid.
    assert prepare_signals(samples).is_empty()
    samples.write_csv(source, quote_style="always")
    analyze_file(source, target, horizons_s=(1,))
    signals = pl.read_parquet(target / "signals.parquet")
    assert signals["observed_timestamp_ms"].to_list() == [T0]


@pytest.mark.parametrize("include_event", [False, True], ids=["legacy-lag", "event"])
def test_reference_must_be_valid_at_receipt_before_entry_or_exit(
    tmp_path, include_event,
):
    path, target = tmp_path / "capture.csv", tmp_path / "research"
    rows = []
    for offset, age, book_age in [
        (0, "1", "0"),
        (1000, "11", "0"),  # event 1 ms after its supposed receipt
        (1020, "10.00000000000000001", "0"),
        (1030, "10", "0.00000000000000001"),
        (1100, "10.0", "1.0"),  # valid at receipt, exactly at the tolerance
    ]:
        row = observation(
            offset, reference_lag_ms=10, reference_receive_age_ms=age, book_age_ms=book_age,
        )
        if include_event:
            row["reference_timestamp_ms"] = T0 + offset - 10
        rows.append(row)
    pl.DataFrame(rows).write_csv(path)
    analyze_file(path, target, horizons_s=(1,), max_match_lag_ms=100)
    retained = pl.read_parquet(target / "signals.parquet")
    assert retained["observed_timestamp_ms"].to_list() == [T0, T0 + 1100]
    assert retained["event_age_ms"].to_list() == [1, 10]
    outcomes = pl.read_parquet(target / "forward_outcomes.parquet")
    assert outcomes["forward_match_lag_ms"].to_list() == [100, None]
    config = json.loads((target / "analysis_config.json").read_text())
    assert config["unverified_or_late_observations"] == 3


def test_disabling_freshness_filter_keeps_old_receipts_but_rejects_clock_conflicts():
    rows = [
        observation(0, reference_receive_age_ms=6000, reference_lag_ms=6000),
        observation(1, reference_receive_age_ms=1, reference_lag_ms=0),
        observation(2, reference_lag_ms=T0 + 3),  # negative event time
        observation(3, reference_receive_age_ms=-1),
        observation(4, book_age_ms=-1),
    ]
    signals = prepare_signals(pl.DataFrame(rows), max_event_age_ms=None)
    assert signals["observed_timestamp_ms"].to_list() == [T0]


def test_no_negative_book_receipt_even_if_freshness_filter_is_disabled():
    rows = [observation(0, book_age_ms=T0), observation(1, book_age_ms=T0 + 2)]
    signals = prepare_signals(pl.DataFrame(rows), max_event_age_ms=None)
    assert signals["observed_timestamp_ms"].to_list() == [T0]
