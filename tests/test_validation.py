from datetime import datetime
from zoneinfo import ZoneInfo

import polars as pl
import pytest

from bstocks_alpha.research import forward_outcomes, label_us_equity_sessions
from bstocks_alpha.validation import (
    CostModel,
    apply_cost_model,
    chronological_holdout,
    purge_overlapping_labels,
    summarize_holdout,
)

NY = ZoneInfo("America/New_York")


def epoch_ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def test_market_date_uses_new_york_calendar_date() -> None:
    frame = pl.DataFrame(
        {
            "observed_timestamp_ms": [
                epoch_ms(datetime(2026, 10, 1, 0, 30, tzinfo=ZoneInfo("UTC")))
            ]
        }
    )
    result = label_us_equity_sessions(frame)
    assert result["market_date"].to_list() == ["2026-09-30"]
    assert result["market_session"].to_list() == ["CLOSED"]


def test_cost_model_subtracts_round_trip_costs_and_short_borrow() -> None:
    outcomes = pl.DataFrame(
        {
            "preferred_side": ["LONG", "SHORT"],
            "horizon_s": [60, 86_400],
            "observed_timestamp_ms": [1_000, 1_000],
            "_future_timestamp_ms": [61_000, 86_401_000],
            "forward_trade_return_bps": [50.0, 50.0],
        }
    )
    result = apply_cost_model(
        outcomes,
        CostModel(
            taker_fee_bps_per_side=10.0,
            slippage_bps_per_side=2.0,
            short_borrow_bps_per_day=5.0,
        ),
    )

    rows = result.to_dicts()
    assert rows[0]["total_cost_bps"] == pytest.approx(24.0)
    assert rows[0]["net_forward_trade_return_bps"] == pytest.approx(26.0)
    assert rows[1]["borrow_cost_bps"] == pytest.approx(5.0)
    assert rows[1]["total_cost_bps"] == pytest.approx(29.0)
    assert rows[1]["net_forward_trade_return_bps"] == pytest.approx(21.0)


def test_short_borrow_follows_the_matched_exit_and_skips_unfilled_rows() -> None:
    signals = pl.DataFrame({
        "observed_timestamp_ms": [1_000, 3_500],
        "symbol": ["EXAMPLE"] * 2, "preferred_side": ["SHORT"] * 2,
        "bid": [100.0, 98.0], "ask": [101.0, 99.0],
        "mid": [100.5, 98.5], "basis_bps": [5.0, 0.0],
    })
    labels = forward_outcomes(signals, horizons_s=(1,), max_match_lag_ms=1_500)
    priced = apply_cost_model(labels, CostModel(0.0, 0.0, 864.0))
    assert priced["borrow_cost_bps"].to_list() == [pytest.approx(0.025), None]
    assert priced["total_cost_bps"].to_list() == [pytest.approx(0.025), None]
    assert priced["net_forward_trade_return_bps"][0] == pytest.approx(100.0 - 0.025)


def test_legacy_match_lag_recovers_duration_and_rejects_unverified_short_costs() -> None:
    labels = pl.DataFrame({
        "preferred_side": ["SHORT", "SHORT", "SHORT", "LONG"],
        "horizon_s": [1] * 4, "forward_match_lag_ms": [1_500, None, -1, None],
        "forward_trade_return_bps": [2.0] * 4,
    })
    model = CostModel(0.0, 0.0, 864.0)
    assert apply_cost_model(labels, model)["borrow_cost_bps"].to_list() == [
        pytest.approx(0.025), None, None, 0.0,
    ]
    no_timing = labels.drop("forward_match_lag_ms")
    assert apply_cost_model(no_timing, model)["net_forward_trade_return_bps"].to_list() == [
        None, None, None, 2.0,
    ]
    assert apply_cost_model(no_timing, CostModel(0, 0, 0))["borrow_cost_bps"].to_list() == [0.0] * 4


def test_recorded_exit_cannot_precede_target_or_disagree_with_match_lag() -> None:
    labels = pl.DataFrame({
        "preferred_side": ["SHORT"] * 4, "horizon_s": [1] * 4,
        "observed_timestamp_ms": [1_000] * 4, "_future_timestamp_ms": [1_999, 2_001, None, 2_001],
        "forward_match_lag_ms": [None, 2, 1, 1], "forward_trade_return_bps": [4.0] * 4,
    })
    costs = apply_cost_model(labels, CostModel(0.0, 0.0, 864.0))["borrow_cost_bps"].to_list()
    assert costs == [None, None, None, pytest.approx(0.01001)]


def _legacy_short_costs(**columns):
    # One basis point per millisecond makes the recovered duration directly observable.
    labels = pl.DataFrame(columns).with_columns(
        preferred_side=pl.lit("SHORT"), forward_trade_return_bps=pl.lit(10.0),
    )
    priced = apply_cost_model(labels, CostModel(0, 0, 86_400_000))
    return priced["borrow_cost_bps"].to_list()


def test_legacy_integer_clocks_widen_before_seconds_conversion_and_lag_addition():
    clocks = {
        "horizon_s": pl.Series([30 * 86_400, 50 * 86_400, 1], dtype=pl.Int32),
        "forward_match_lag_ms": pl.Series([25, 25, 2**31 - 500], dtype=pl.Int32),
    }
    assert _legacy_short_costs(**clocks) == [2_592_000_025, 4_320_000_025, 2**31 + 500]
    assert _legacy_short_costs(
        **clocks, observed_timestamp_ms=[1000] * 3,
        _future_timestamp_ms=[2_592_001_025, 25_033_729, 2**31 + 1500],
    ) == [2_592_000_025, None, 2**31 + 500]


def test_unsigned_exit_before_entry_cannot_wrap_to_a_valid_duration():
    clocks = {
        "horizon_s": [1, 1],
        "observed_timestamp_ms": pl.Series([2**32 - 500, 500], dtype=pl.UInt32),
        "_future_timestamp_ms": pl.Series([500, 1501], dtype=pl.UInt32),
    }
    assert _legacy_short_costs(**clocks) == [None, 1001]
    assert _legacy_short_costs(**clocks, forward_match_lag_ms=[0, None]) == [None, 1001]
    # Mixed UInt64 and Int64 operands can silently lose the deciding millisecond.
    assert _legacy_short_costs(
        horizon_s=[1, 1], observed_timestamp_ms=pl.Series([2**53 + 1] * 2, dtype=pl.UInt64),
        _future_timestamp_ms=[2**53 + 1000, 2**53 + 1001],
    ) == [None, 1000]


def test_legacy_lag_and_reconstructed_clocks_must_fit_int64():
    maximum = 2**63 - 1
    assert _legacy_short_costs(
        horizon_s=[1, 1, 2**64 // 1000 + 1],
        forward_match_lag_ms=[maximum - 1000, maximum - 999, 0],
    ) == [float(maximum), None, None]
    timing = {"horizon_s": [1, 1], "forward_match_lag_ms": [0, 0]}
    assert _legacy_short_costs(
        **timing, observed_timestamp_ms=[maximum - 1000, maximum - 999],
    ) == [1000, None]
    assert _legacy_short_costs(**timing, _future_timestamp_ms=[1000, 999]) == [1000, None]


@pytest.mark.parametrize("lag", [
    [None, 0.5], [None, float("inf")], [None, False], [None, "invalid"],
    pl.Series([None, 2**64 - 1], dtype=pl.UInt64),
])
def test_invalid_lag_is_not_a_missing_lag(lag):
    assert _legacy_short_costs(
        horizon_s=[1.0, 1.0], forward_match_lag_ms=lag,
        observed_timestamp_ms=[500.0, 500.0], _future_timestamp_ms=[1500.0, 1500.0],
    ) == [1000, None]


def test_legacy_float_times_must_be_whole_before_conversion():
    assert _legacy_short_costs(
        horizon_s=[1.0, 1.5, 1.0], forward_match_lag_ms=[25.0, 0.0, 0.5],
    ) == [1025, None, None]
    assert _legacy_short_costs(
        horizon_s=[1], observed_timestamp_ms=[500.5], _future_timestamp_ms=[1500.5],
    ) == [None]


@pytest.mark.parametrize(("dtype", "limit"), [(pl.Float32, 2**24), (pl.Float64, 2**53)])
def test_legacy_float_clocks_must_still_distinguish_adjacent_milliseconds(dtype, limit):
    assert _legacy_short_costs(
        horizon_s=[1, 1], observed_timestamp_ms=[limit - 1001, limit - 1000],
        _future_timestamp_ms=pl.Series([limit - 1, limit], dtype=dtype),
    ) == [1000, None]


@pytest.mark.parametrize("rate", [float("nan"), float("inf")])
def test_non_finite_borrow_rate_is_rejected(rate: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        CostModel(short_borrow_bps_per_day=rate)


def test_chronological_holdout_splits_whole_market_dates() -> None:
    outcomes = pl.DataFrame(
        {
            "market_date": [
                "2026-09-28",
                "2026-09-29",
                "2026-09-30",
                "2026-10-01",
            ],
            "symbol": ["SPYBUSDT"] * 4,
        }
    )
    split = chronological_holdout(outcomes, test_fraction=0.25)
    assert split.cutoff_date == "2026-09-30"
    assert split.train_dates == 3
    assert split.test_dates == 1
    assert split.frame["sample"].to_list() == ["TRAIN", "TRAIN", "TRAIN", "TEST"]


def test_chronological_holdout_marks_single_day_unsplit() -> None:
    outcomes = pl.DataFrame({"market_date": ["2026-09-30"], "symbol": ["SPYBUSDT"]})
    split = chronological_holdout(outcomes)
    assert split.cutoff_date is None
    assert split.frame["sample"].to_list() == ["UNSPLIT"]


def test_holdout_uses_the_observed_exit_across_dst_midnight() -> None:
    # November 1 is a 25-hour New York date. The TEST date starts at 05:00 UTC.
    boundary = epoch_ms(datetime(2026, 11, 2, tzinfo=NY))
    outcomes = pl.DataFrame(
        {
            "market_date": ["2026-11-01"] * 4 + ["2026-11-02"],
            "_future_timestamp_ms": [boundary - 1, boundary, boundary + 1, None, boundary + 1000],
            "net_forward_trade_return_bps": [5.0, 99.0, 100.0, None, 2.0],
        }
    )
    split = chronological_holdout(outcomes, test_fraction=0.5)
    assert split.frame["sample"].to_list() == ["TRAIN", "PURGED", "PURGED", "TRAIN", "TEST"]
    assert split.frame.height == outcomes.height


def test_legacy_join_collision_cannot_hide_a_cross_date_exit_or_shorten_borrow(tmp_path):
    # An older forward join kept a stale left timestamp and computed lag from it.
    # Its true match was renamed by Polars and landed exactly on the TEST boundary.
    boundary = epoch_ms(datetime(2026, 11, 2, tzinfo=NY))
    labels = pl.DataFrame({
        "market_date": ["2026-11-01", "2026-11-02"],
        "observed_timestamp_ms": [boundary - 1_500, boundary],
        "preferred_side": ["SHORT", "SHORT"], "horizon_s": [1, 1],
        "_future_timestamp_ms": [boundary - 500, None],
        "_future_timestamp_ms_right": [boundary, None],
        "forward_match_lag_ms": [0, None],
        "forward_trade_return_bps": [-300.0, None],
    })
    path = tmp_path / "forward_outcomes.parquet"
    labels.write_parquet(path)
    saved = pl.read_parquet(path)
    with pytest.raises(ValueError, match="_future_timestamp_ms_right"):
        chronological_holdout(saved)
    with pytest.raises(ValueError, match="_future_timestamp_ms_right"):
        apply_cost_model(saved, CostModel(0, 0, 864))
    assert pl.read_parquet(path).equals(labels)


@pytest.mark.parametrize("field", ["bid", "ask", "mid", "basis_bps"])
def test_legacy_price_collision_blocks_costs_and_fold_reuse_even_without_borrow(field):
    # Older exports dropped the unsuffixed price after using it. A null on the
    # right may mean an unmatched label was incorrectly filled from the left.
    suffix = f"_future_{field}_right"
    labels = pl.DataFrame({
        "market_date": ["2026-09-01"], "sample": ["TRAIN"],
        "preferred_side": ["LONG"], "forward_trade_return_bps": [50.0],
        "_future_timestamp_ms": [epoch_ms(datetime(2026, 9, 1, 12, tzinfo=NY))],
        suffix: [None],
    })
    with pytest.raises(ValueError, match=suffix):
        apply_cost_model(labels, CostModel(0, 0, 0))
    with pytest.raises(ValueError, match=suffix):
        chronological_holdout(labels)
    net_only = labels.rename({"forward_trade_return_bps": "net_forward_trade_return_bps"})
    with pytest.raises(ValueError, match=suffix):
        purge_overlapping_labels(net_only, train_before="2026-09-02", test_through="2026-09-03")


@pytest.mark.parametrize("label", ["forward_mid_return_bps", "basis_convergence_bps"])
def test_projected_outcomes_still_need_unambiguous_in_window_exits(label):
    boundary = epoch_ms(datetime(2026, 11, 2, tzinfo=NY))
    projected = pl.DataFrame({
        "market_date": ["2026-11-01", "2026-11-02"],
        label: [2.0, None],
        "_future_timestamp_ms": [boundary, None],
    })
    split = chronological_holdout(projected)
    assert split.frame["sample"].to_list() == ["PURGED", "TEST"]
    collision = projected.with_columns(_future_mid_right=pl.lit(99.0))
    for frame in (collision, collision.head(1)):
        with pytest.raises(ValueError, match="_future_mid_right"):
            chronological_holdout(frame)
    with pytest.raises(ValueError, match="Missing _future_timestamp_ms"):
        chronological_holdout(projected.drop("_future_timestamp_ms"))


def test_legacy_lag_and_unrelated_extension_columns_remain_usable():
    labels = pl.DataFrame({
        "preferred_side": ["SHORT"], "horizon_s": [1], "forward_match_lag_ms": [500],
        "forward_trade_return_bps": [10.0], "symbol_right": ["TEST"],
        "_future_volume_right": [20], "_future_bid_right_note": ["note"],
    })
    priced = apply_cost_model(labels, CostModel(0, 0, 864))
    assert priced["borrow_cost_bps"].item() == pytest.approx(0.015)
    assert priced.select(labels.columns).equals(labels)


def test_holdout_rejects_a_scored_label_without_a_verifiable_exit() -> None:
    frame = pl.DataFrame(
        {"market_date": ["2026-09-01", "2026-09-02"], "net_forward_trade_return_bps": [5.0, 2.0]}
    )
    with pytest.raises(ValueError, match="_future_timestamp_ms"):
        chronological_holdout(frame)
    with pytest.raises(ValueError, match="_future_timestamp_ms"):
        chronological_holdout(
            frame.with_columns(pl.lit(None, dtype=pl.Int64).alias("_future_timestamp_ms"))
        )


def test_holdout_summary_uses_net_returns() -> None:
    outcomes = pl.DataFrame(
        {
            "sample": ["TRAIN", "TEST"],
            "horizon_s": [5, 5],
            "market_session": ["REGULAR", "REGULAR"],
            "freshness_bucket": ["0-1s", "0-1s"],
            "edge_bucket": [">25", ">25"],
            "preferred_side": ["LONG", "LONG"],
            "gross_convergence_edge_bps": [40.0, 40.0],
            "total_cost_bps": [20.0, 20.0],
            "forward_trade_return_bps": [30.0, 10.0],
            "net_forward_trade_return_bps": [10.0, -10.0],
            "basis_convergence_bps": [20.0, 5.0],
        }
    )
    summary = summarize_holdout(outcomes)
    assert summary.height == 2
    test_row = summary.filter(pl.col("sample") == "TEST").to_dicts()[0]
    assert test_row["mean_net_forward_trade_bps"] == pytest.approx(-10.0)
    assert test_row["net_positive_rate"] == pytest.approx(0.0)
    with pytest.raises(ValueError, match="_future_ask_right"):
        summarize_holdout(outcomes.with_columns(_future_ask_right=pl.lit(103.0)))
