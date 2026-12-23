"""Cost sensitivity and chronological out-of-sample validation."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from math import floor, isfinite

import polars as pl

MATCHED_EXIT_MS = "_future_timestamp_ms"
QUOTE_VALUES = ("bid", "ask", "mid", "basis_bps")
FUTURE_PRICE_FIELDS = tuple(f"_future_{name}" for name in QUOTE_VALUES)
_EXIT_COLLISIONS = frozenset(f"{name}_right" for name in (MATCHED_EXIT_MS, *FUTURE_PRICE_FIELDS))
OUTCOME_LABELS = (
    "forward_trade_return_bps", "net_forward_trade_return_bps",
    "forward_mid_return_bps", "basis_convergence_bps",
)


def reject_ambiguous_exits(columns: Iterable[str]) -> None:
    """Reject old Polars joins that may have priced or timed labels from the left row."""
    # The unsuffixed prices were dropped after computing returns. Neither a
    # missing price nor a consistent lag proves that the right match was used.
    conflicts = sorted(_EXIT_COLLISIONS.intersection(columns))
    if conflicts:
        raise ValueError(
            f"Ambiguous exit columns: {conflicts}. Rebuild labels from the original observations"
        )


@dataclass(frozen=True, slots=True)
class CostModel:
    """Simple additive bps cost model around already spread-crossing returns."""

    taker_fee_bps_per_side: float = 10.0
    slippage_bps_per_side: float = 0.0
    short_borrow_bps_per_day: float = 0.0

    def __post_init__(self) -> None:
        values = (
            self.taker_fee_bps_per_side,
            self.slippage_bps_per_side,
            self.short_borrow_bps_per_day,
        )
        if any(not isfinite(value) or value < 0 for value in values):
            raise ValueError("cost assumptions must be finite and non-negative")


@dataclass(frozen=True, slots=True)
class HoldoutSplit:
    frame: pl.DataFrame
    cutoff_date: str | None
    train_dates: int
    test_dates: int


def _matched_holding_ms(outcomes: pl.DataFrame) -> pl.Expr:
    schema = outcomes.schema
    maximum = 2**63 - 1

    def whole(name: str) -> pl.Expr:
        # Accept only nonnegative Int64 values, then widen before arithmetic.
        # Float clocks must be whole and still distinguish adjacent integers.
        dtype = schema.get(name, pl.Null)
        value = pl.col(name)
        if dtype.is_float():
            limit = 2**24 if dtype == pl.Float32 else 2**53
            value = pl.when((value < limit) & (value == value.floor())).then(value)
        elif not dtype.is_integer():
            return pl.lit(None, dtype=pl.Int128)
        integer = value.cast(pl.Int64, strict=False)
        return pl.when(integer >= 0).then(integer.cast(pl.Int128))

    entry = "observed_timestamp_ms"
    lag = "forward_match_lag_ms"
    target_ms = whole("horizon_s") * 1_000
    if MATCHED_EXIT_MS in schema and entry in schema:
        duration = whole(MATCHED_EXIT_MS) - whole(entry)
        valid = duration >= target_ms
        if lag in schema:
            # Only a genuinely absent lag can defer to the two recorded clocks.
            valid &= pl.col(lag).is_null() | (duration == target_ms + whole(lag))
    elif lag in schema:
        # Older exports can reconstruct the duration from lag alone. Any
        # retained endpoint must also allow the other one to fit the clock.
        duration = target_ms + whole(lag)
        valid = duration <= maximum
        if MATCHED_EXIT_MS in schema:
            valid &= whole(MATCHED_EXIT_MS) >= duration
        elif entry in schema:
            valid &= whole(entry) + duration <= maximum
    else:
        return pl.lit(None, dtype=pl.Float64)
    return pl.when((target_ms > 0) & valid).then(duration)


def apply_cost_model(outcomes: pl.DataFrame, model: CostModel) -> pl.DataFrame:
    """Subtract taker fees, additional slippage and prorated short borrow from gross return."""
    reject_ambiguous_exits(outcomes.columns)
    round_trip_fee_bps = 2.0 * model.taker_fee_bps_per_side
    round_trip_slippage_bps = 2.0 * model.slippage_bps_per_side

    short_borrow = pl.lit(0.0)
    if model.short_borrow_bps_per_day:
        short_borrow = _matched_holding_ms(outcomes) * (model.short_borrow_bps_per_day / 86_400_000)
    borrow_cost = (
        pl.when(pl.col("forward_trade_return_bps").is_null())
        .then(None)
        .when(pl.col("preferred_side") == "SHORT")
        .then(short_borrow)
        .otherwise(0.0)
        .alias("borrow_cost_bps")
    )

    return (
        outcomes.with_columns(
            pl.lit(round_trip_fee_bps).alias("round_trip_fee_bps"),
            pl.lit(round_trip_slippage_bps).alias("round_trip_slippage_bps"),
            borrow_cost,
        )
        .with_columns(
            (
                pl.col("round_trip_fee_bps")
                + pl.col("round_trip_slippage_bps")
                + pl.col("borrow_cost_bps")
            ).alias("total_cost_bps")
        )
        .with_columns(
            (pl.col("forward_trade_return_bps") - pl.col("total_cost_bps")).alias(
                "net_forward_trade_return_bps"
            )
        )
    )


def purge_overlapping_labels(
    tagged: pl.DataFrame, *, train_before: str, test_through: str,
) -> pl.DataFrame:
    """Keep the matched exit inside its window, retaining excluded rows for audit."""
    labels = [name for name in OUTCOME_LABELS if name in tagged.columns]
    if not labels:
        return tagged  # Plain date partitions have no outcome labels.
    reject_ambiguous_exits(tagged.columns)
    if MATCHED_EXIT_MS not in tagged.columns:
        raise ValueError(f"Missing {MATCHED_EXIT_MS}: rebuild labels from the original observations")
    scored = pl.any_horizontal(pl.col(name).is_not_null() for name in labels)
    if tagged.select((scored & pl.col(MATCHED_EXIT_MS).is_null()).any()).item():
        raise ValueError(f"A scored return is missing its observed exit ({MATCHED_EXIT_MS})")

    exit_date = (
        pl.from_epoch(pl.col(MATCHED_EXIT_MS), time_unit="ms")
        .dt.convert_time_zone("America/New_York")
        .dt.date()
    )
    crosses_train = (pl.col("sample") == "TRAIN") & (exit_date >= date.fromisoformat(train_before))
    crosses_test = (pl.col("sample") == "TEST") & (exit_date > date.fromisoformat(test_through))
    return tagged.with_columns(
        pl.when(crosses_train | crosses_test)
        .then(pl.lit("PURGED"))
        .otherwise(pl.col("sample"))
        .alias("sample")
    )


def chronological_holdout(
    outcomes: pl.DataFrame,
    *,
    test_fraction: float = 0.30,
) -> HoldoutSplit:
    """Split whole New York market dates chronologically; never randomize individual rows."""
    if not 0 < test_fraction < 1:
        raise ValueError("test_fraction must be between 0 and 1")
    if "market_date" not in outcomes.columns:
        raise ValueError("market_date is required for chronological holdout")

    dates = sorted(outcomes["market_date"].drop_nulls().unique().to_list())
    if len(dates) < 2:
        if any(name in outcomes.columns for name in OUTCOME_LABELS):
            reject_ambiguous_exits(outcomes.columns)
        return HoldoutSplit(
            frame=outcomes.with_columns(pl.lit("UNSPLIT").alias("sample")),
            cutoff_date=None,
            train_dates=len(dates),
            test_dates=0,
        )

    train_date_count = floor(len(dates) * (1.0 - test_fraction))
    train_date_count = max(1, min(len(dates) - 1, train_date_count))
    cutoff_date = str(dates[train_date_count - 1])

    tagged = outcomes.with_columns(
        pl.when(pl.col("market_date").is_null())
        .then(pl.lit("UNSPLIT"))
        .when(pl.col("market_date") <= cutoff_date)
        .then(pl.lit("TRAIN"))
        .otherwise(pl.lit("TEST"))
        .alias("sample")
    )
    return HoldoutSplit(
        frame=purge_overlapping_labels(
            tagged, train_before=str(dates[train_date_count]), test_through=str(dates[-1]),
        ),
        cutoff_date=cutoff_date,
        train_dates=train_date_count,
        test_dates=len(dates) - train_date_count,
    )


def summarize_holdout(outcomes: pl.DataFrame) -> pl.DataFrame:
    """Compare gross and cost-adjusted outcomes between chronological train/test samples."""
    required = {"sample", "net_forward_trade_return_bps", "total_cost_bps"}
    missing = sorted(required - set(outcomes.columns))
    if missing:
        raise ValueError(f"Holdout summary missing required columns: {missing}")
    reject_ambiguous_exits(outcomes.columns)

    return (
        outcomes.filter(pl.col("sample") != "PURGED").group_by(
            "sample",
            "horizon_s",
            "market_session",
            "freshness_bucket",
            "edge_bucket",
            "preferred_side",
        )
        .agg(
            pl.len().alias("signals"),
            pl.col("net_forward_trade_return_bps").count().alias("matched"),
            pl.col("gross_convergence_edge_bps").mean().alias("mean_signal_edge_bps"),
            pl.col("total_cost_bps").mean().alias("mean_total_cost_bps"),
            pl.col("forward_trade_return_bps").mean().alias("mean_gross_forward_trade_bps"),
            pl.col("net_forward_trade_return_bps").mean().alias("mean_net_forward_trade_bps"),
            pl.col("net_forward_trade_return_bps")
            .median()
            .alias("median_net_forward_trade_bps"),
            (pl.col("net_forward_trade_return_bps") > 0).mean().alias("net_positive_rate"),
            pl.col("basis_convergence_bps").mean().alias("mean_basis_convergence_bps"),
        )
        .sort(
            "sample",
            "horizon_s",
            "market_session",
            "freshness_bucket",
            "edge_bucket",
            "preferred_side",
        )
    )
