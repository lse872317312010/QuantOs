import polars as pl
import pytest

from bstocks_alpha.uncertainty import daily_net_summary, date_cluster_bootstrap


def outcome(
    market_date: str,
    net_bps: float,
    *,
    sample: str = "TEST",
    symbol: str = "SPYBUSDT",
) -> dict[str, object]:
    return {
        "sample": sample,
        "market_date": market_date,
        "horizon_s": 5,
        "market_session": "REGULAR",
        "edge_bucket": ">25",
        "preferred_side": "LONG",
        "symbol": symbol,
        "net_forward_trade_return_bps": net_bps,
        "gross_convergence_edge_bps": 40.0,
    }


def test_daily_summary_collapses_intraday_rows_to_one_date_cluster() -> None:
    frame = pl.DataFrame(
        [
            outcome("2026-09-28", 10.0),
            outcome("2026-09-28", 30.0),
            outcome("2026-09-29", -5.0),
        ]
    )
    daily = daily_net_summary(frame)
    assert daily.height == 2

    first = daily.filter(pl.col("market_date") == "2026-09-28").to_dicts()[0]
    assert first["matched_trades"] == 2
    assert first["daily_mean_net_bps"] == pytest.approx(20.0)


def test_daily_summary_rejects_saved_exit_collisions_before_aggregation() -> None:
    frame = pl.DataFrame([outcome("2026-09-28", 10.0), outcome("2026-09-28", 30.0)])
    extended = frame.with_columns(bid_right=pl.lit(101.0))
    assert daily_net_summary(extended).equals(daily_net_summary(frame))
    with pytest.raises(ValueError, match="_future_bid_right"):
        daily_net_summary(extended.with_columns(_future_bid_right=pl.lit(99.0)))


def test_date_cluster_bootstrap_constant_days_has_exact_interval() -> None:
    frame = pl.DataFrame(
        [outcome(f"2026-09-{day:02d}", 5.0) for day in range(20, 25)]
    )
    daily = daily_net_summary(frame)
    result = date_cluster_bootstrap(
        daily,
        resamples=200,
        confidence=0.95,
        min_dates=5,
        seed=123,
    ).to_dicts()[0]

    assert result["status"] == "OK"
    assert result["market_dates"] == 5
    assert result["ci_low_bps"] == pytest.approx(5.0)
    assert result["ci_high_bps"] == pytest.approx(5.0)
    assert result["ci_excludes_zero"] is True


def test_date_cluster_bootstrap_marks_small_samples_insufficient() -> None:
    frame = pl.DataFrame(
        [
            outcome("2026-09-28", 10.0),
            outcome("2026-09-29", -5.0),
        ]
    )
    daily = daily_net_summary(frame)
    result = date_cluster_bootstrap(daily, min_dates=5).to_dicts()[0]

    assert result["status"] == "INSUFFICIENT_DATES"
    assert result["market_dates"] == 2
    assert result["ci_low_bps"] is None
    assert result["ci_high_bps"] is None
    assert result["ci_excludes_zero"] is None


@pytest.mark.parametrize(("resamples", "expected"), [(1, (0.6, 0.6)), (53, (-2.44, 5.2))])
def test_seeded_percentile_interval(resamples, expected):
    daily = daily_net_summary(pl.DataFrame([
        outcome(f"2026-09-{day:02d}", value)
        for day, value in enumerate([-8.0, -2.0, 1.0, 5.0, 13.0], 20)
    ]))
    row = date_cluster_bootstrap(
        daily, resamples=resamples, confidence=0.8, seed=123,
    ).to_dicts()[0]
    assert (row["ci_low_bps"], row["ci_high_bps"]) == pytest.approx(expected)


def test_cluster_trade_count_exceeds_int64_without_wrapping():
    daily = daily_net_summary(pl.DataFrame([
        outcome("2026-09-20", 1.0), outcome("2026-09-21", 2.0),
    ])).with_columns(pl.lit(2**62, dtype=pl.Int64).alias("matched_trades"))
    assert date_cluster_bootstrap(daily)["matched_trades"].item() == 2**63
