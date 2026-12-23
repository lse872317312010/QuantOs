"""Offline forward-return research for collected bStocks basis observations."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, date, datetime, time, timedelta
from numbers import Integral
from pathlib import Path
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import polars as pl

from .capture_time import ISO_CAPTURE_PATTERN, check_capture_header
from .promotion import research_promotion_gate
from .robustness import threshold_stability_report
from .uncertainty import daily_net_summary, date_cluster_bootstrap
from .validation import (
    FUTURE_PRICE_FIELDS,
    MATCHED_EXIT_MS,
    OUTCOME_LABELS,
    QUOTE_VALUES,
    CostModel,
    apply_cost_model,
    chronological_holdout,
    reject_ambiguous_exits,
    summarize_holdout,
)
from .walkforward import summarize_walk_forward, walk_forward_threshold_report

NY = ZoneInfo("America/New_York")
MAX_MS = 2**63 - 1
EDGE_VALUES = ("long_convergence_bps", "short_convergence_bps", "gross_convergence_edge_bps")
MARKET_VALUES = (*QUOTE_VALUES, *EDGE_VALUES)
PAIR_CLOCKS = (
    "observed_timestamp_ms", "available_timestamp_ms", "reference_timestamp_ms", "reference_lag_ms",
    "book_age_ms", "reference_receive_age_ms",
)
REQUIRED_COLUMNS = {
    "observed_timestamp_ms",
    "symbol",
    *MARKET_VALUES,
    "book_age_ms",
    "reference_receive_age_ms",
    "reference_lag_ms",
}
OUTCOME_COLUMNS = {
    MATCHED_EXIT_MS, *FUTURE_PRICE_FIELDS, "_target_timestamp_ms", "horizon_s",
    "forward_match_lag_ms", *OUTCOME_LABELS, "round_trip_fee_bps",
    "round_trip_slippage_bps", "borrow_cost_bps", "total_cost_bps", "sample",
}


def _reject_outcome_columns(frame: pl.DataFrame) -> None:
    # Polars suffixes the joined column on collision. An old exit on the left
    # would then date a new return, or an old price could replace the matched one.
    reject_ambiguous_exits(frame.columns)
    conflicts = sorted(OUTCOME_COLUMNS.intersection(frame.columns))
    if conflicts:
        raise ValueError(
            f"Unexpected outcome columns {conflicts}. Rebuild labels from the original observations"
        )


def _require_columns(frame: pl.DataFrame, required: set[str] = REQUIRED_COLUMNS) -> None:
    missing = sorted(required - set(frame.columns))
    if missing:
        raise ValueError(f"Dataset is missing required columns: {missing}")


def _require_symbols(frame: pl.DataFrame) -> None:
    # Follow quote_audit's key rule. Trim only to detect blanks, never to join.
    if (
        frame.schema.get("symbol") != pl.String
        or frame["symbol"].str.strip_chars().eq("").fill_null(True).any()
    ):
        raise ValueError("Every symbol must be a nonblank string in the original observations")


def _to_epoch_ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _session_windows(start: date, end: date) -> pl.DataFrame:
    """Build XNYS regular/pre/after-market boundaries in epoch milliseconds."""
    calendar = xcals.get_calendar(
        "XNYS",
        start=(start - timedelta(days=7)).isoformat(),
        end=(end + timedelta(days=7)).isoformat(),
    )
    sessions = calendar.sessions_in_range(start.isoformat(), end.isoformat())
    rows: list[dict[str, object]] = []

    for session in sessions:
        open_utc = calendar.session_open(session).to_pydatetime().astimezone(UTC)
        close_utc = calendar.session_close(session).to_pydatetime().astimezone(UTC)
        local_date = open_utc.astimezone(NY).date()
        pre_open_utc = datetime.combine(local_date, time(4, 0), tzinfo=NY).astimezone(UTC)
        after_close_utc = datetime.combine(local_date, time(20, 0), tzinfo=NY).astimezone(UTC)

        rows.append(
            {
                "session_date": local_date.isoformat(),
                "pre_open_ms": _to_epoch_ms(pre_open_utc),
                "open_ms": _to_epoch_ms(open_utc),
                "close_ms": _to_epoch_ms(close_utc),
                "after_close_ms": _to_epoch_ms(after_close_utc),
            }
        )

    return pl.DataFrame(
        rows,
        schema={
            "session_date": pl.String,
            "pre_open_ms": pl.Int64,
            "open_ms": pl.Int64,
            "close_ms": pl.Int64,
            "after_close_ms": pl.Int64,
        },
    )


def label_us_equity_sessions(frame: pl.DataFrame) -> pl.DataFrame:
    """Label PRE / REGULAR / AFTER / CLOSED using the XNYS exchange calendar."""
    if frame.is_empty():
        return frame.with_columns(
            pl.lit(None, dtype=pl.String).alias("market_date"),
            pl.lit(None, dtype=pl.String).alias("session_date"),
            pl.lit(None, dtype=pl.String).alias("market_session"),
        )

    frame = frame.with_columns(
        pl.from_epoch(pl.col("observed_timestamp_ms"), time_unit="ms")
        .dt.convert_time_zone("America/New_York")
        .dt.date()
        .cast(pl.String)
        .alias("market_date")
    )

    start = date.fromisoformat(frame["market_date"].min())
    end = date.fromisoformat(frame["market_date"].max())
    windows = _session_windows(start, end).sort("pre_open_ms")

    joined = frame.sort("observed_timestamp_ms").join_asof(
        windows,
        left_on="observed_timestamp_ms",
        right_on="pre_open_ms",
        strategy="backward",
    )

    joined = joined.with_columns(
        pl.when(
            pl.col("session_date").is_null()
            | (pl.col("observed_timestamp_ms") > pl.col("after_close_ms"))
        )
        .then(pl.lit("CLOSED"))
        .when(pl.col("observed_timestamp_ms") < pl.col("open_ms"))
        .then(pl.lit("PRE"))
        .when(pl.col("observed_timestamp_ms") <= pl.col("close_ms"))
        .then(pl.lit("REGULAR"))
        .otherwise(pl.lit("AFTER"))
        .alias("market_session")
    ).with_columns(
        pl.when(pl.col("market_session") == "CLOSED")
        .then(pl.lit(None, dtype=pl.String))
        .otherwise(pl.col("session_date"))
        .alias("session_date")
    )

    return joined.drop("pre_open_ms", "open_ms", "close_ms", "after_close_ms")


def _edge_bucket() -> pl.Expr:
    edge = pl.col("gross_convergence_edge_bps")
    return (
        pl.when(edge <= 0)
        .then(pl.lit("<=0"))
        .when(edge <= 5)
        .then(pl.lit("(0,5]"))
        .when(edge <= 10)
        .then(pl.lit("(5,10]"))
        .when(edge <= 25)
        .then(pl.lit("(10,25]"))
        .otherwise(pl.lit(">25"))
        .alias("edge_bucket")
    )


def _freshness_bucket() -> pl.Expr:
    age = pl.col("event_age_ms")
    return (
        pl.when(age <= 1_000)
        .then(pl.lit("0-1s"))
        .when(age <= 5_000)
        .then(pl.lit("1-5s"))
        .when(age <= 30_000)
        .then(pl.lit("5-30s"))
        .otherwise(pl.lit(">30s"))
        .alias("freshness_bucket")
    )


def _whole_ms(name: str) -> pl.Expr:
    # Casting a float to Int64 truncates it. Validate the original decimal text instead.
    return (
        pl.col(name).cast(pl.String).str.strip_chars()
        .str.extract(r"^[+]?([0-9]+)(?:[.]0+)?$", 1)
        .cast(pl.Int64, strict=False)
    )


def _capture_clock() -> tuple[pl.Expr, pl.Expr]:
    text = pl.col("observed_at_utc").cast(pl.String).str.strip_chars(" ")
    instant = text.str.to_datetime("%+", time_unit="us", time_zone="UTC", strict=False)
    return text, instant


def _capture_matches(observed: pl.Expr) -> pl.Expr:
    """Check the optional ISO clock without changing the millisecond research key."""
    text, instant = _capture_clock()
    exact = text.str.contains(f"^{ISO_CAPTURE_PATTERN}$")
    return (text.fill_null("") == "") | (exact & (instant.dt.epoch("ms") == observed))


def _latest_observation(signals: pl.DataFrame) -> datetime:
    """Use the latest verified receipt across symbols, including ties in the last ms."""
    latest_ms = int(signals["observed_timestamp_ms"].max())
    if "observed_at_utc" in signals.columns:
        # Nonblank clocks have already passed _capture_matches. Earlier millisecond
        # buckets cannot contain a later instant. Blank legacy clocks use the ms key.
        _, instant = _capture_clock()
        exact = (
            signals.lazy().filter(pl.col("observed_timestamp_ms") == latest_ms)
            .select(instant.max()).collect().item()
        )
        if exact is not None:
            return exact
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=latest_ms)


def _verified_samples(frame: pl.DataFrame) -> pl.DataFrame:
    """Keep only pairs known at sampling, before choosing entries or exits."""
    check_capture_header(frame.columns)
    _reject_outcome_columns(frame)
    _require_columns(frame)
    _require_symbols(frame)
    clocks = {name: _whole_ms(name) for name in PAIR_CLOCKS if name in frame.columns}
    observed = clocks["observed_timestamp_ms"]
    lag = clocks["reference_lag_ms"]
    legacy = pl.lit(False)
    if "book_update_id" in frame.columns:
        # Parse the original ID before using it as evidence of a stream receipt.
        # An invalid ID cannot establish availability, even if it is non-null.
        update = pl.col("book_update_id").cast(pl.String)
        update_id = update.str.extract(r"^([0-9]+)$", 1).cast(pl.Int64, strict=False)
        frame = frame.with_columns(update_id.alias("book_update_id"))
        legacy = pl.col("book_update_id").is_not_null()
    known = legacy
    if "available_timestamp_ms" in clocks:
        # Only an absent receipt can use the legacy stream rule. An invalid
        # explicit value must not become a null that enables this fallback.
        known = (
            pl.when(pl.col("available_timestamp_ms").is_null())
            .then(legacy)
            .otherwise(clocks["available_timestamp_ms"] <= observed)
        )
    # The reference event must already have been valid when received, even
    # for legacy captures that provide only the lag relative to sampling.
    valid = (
        known & (observed > 0)
        & (clocks["book_age_ms"] <= observed)
        & (clocks["reference_receive_age_ms"] <= lag)
        & (lag <= observed)
    )
    if "reference_timestamp_ms" in clocks:
        valid &= (observed - clocks["reference_timestamp_ms"]) == lag
    if "observed_at_utc" in frame.columns:
        valid &= _capture_matches(observed)
    return frame.lazy().filter(valid).with_columns(**clocks).collect()


def _finite_values(columns: tuple[str, ...]) -> pl.Expr:
    return pl.all_horizontal(pl.col(columns).is_finite()).fill_null(False)


def prepare_signals(
    frame: pl.DataFrame,
    *,
    max_event_age_ms: int | None = 5_000,
    max_reference_lag_ms: int | None = None,
) -> pl.DataFrame:
    """Validate, clean and enrich collected observations for research."""
    return _prepare_verified_signals(
        _verified_samples(frame),
        max_event_age_ms=max_event_age_ms,
        max_reference_lag_ms=max_reference_lag_ms,
    )


def _prepare_verified_signals(
    frame: pl.DataFrame, *, max_event_age_ms: int | None, max_reference_lag_ms: int | None,
) -> pl.DataFrame:
    # CSV inference can give an entirely blank numeric column a string dtype.
    schema = frame.schema
    text_values = [name for name in MARKET_VALUES if schema[name] == pl.String]
    if text_values:
        frame = frame.with_columns(pl.col(text_values).cast(pl.Float64))

    cleaned = frame.filter(
        _finite_values(MARKET_VALUES)
        & (pl.col("bid") > 0)
        & (pl.col("ask") >= pl.col("bid"))
        & (pl.col("mid") > 0)
    ).with_columns(
        pl.max_horizontal("book_age_ms", "reference_receive_age_ms").alias("event_age_ms"),
        pl.when(pl.col("long_convergence_bps") >= pl.col("short_convergence_bps"))
        .then(pl.lit("LONG"))
        .otherwise(pl.lit("SHORT"))
        .alias("preferred_side"),
    )

    if max_event_age_ms is not None:
        cleaned = cleaned.filter(pl.col("event_age_ms") <= max_event_age_ms)
    if max_reference_lag_ms is not None:
        cleaned = cleaned.filter(pl.col("reference_lag_ms") <= max_reference_lag_ms)

    cleaned = cleaned.with_columns(_edge_bucket(), _freshness_bucket())
    return label_us_equity_sessions(cleaned)


def _check_forward_order(clock: pl.Series) -> None:
    # Read the actual keys, including chunk boundaries. is_sorted() can trust
    # caller-provided metadata. Global order implies order within every symbol.
    if clock.null_count() or (clock[1:] < clock[:-1]).any():
        raise ValueError(f"Forward matching requires non-null {clock.name} in ascending order")


def forward_outcomes(
    signals: pl.DataFrame,
    *,
    horizons_s: tuple[int, ...] = (1, 5, 30, 300),
    max_match_lag_ms: int = 2_000,
) -> pl.DataFrame:
    """Join each signal to the first same-symbol observation at/after each target horizon."""
    if not horizons_s or any(
        not isinstance(h, Integral) or isinstance(h, bool) or not 0 < int(h) <= MAX_MS // 1000
        for h in horizons_s
    ):
        raise ValueError("horizons_s must contain positive integers representable in Int64 ms")
    if (
        not isinstance(max_match_lag_ms, Integral) or isinstance(max_match_lag_ms, bool)
        or not 0 <= int(max_match_lag_ms) <= MAX_MS
    ):
        raise ValueError("max_match_lag_ms must be a non-negative Int64 integer")
    horizons_s = tuple(map(int, horizons_s))
    max_match_lag_ms = int(max_match_lag_ms)
    _reject_outcome_columns(signals)
    if signals.is_empty():
        return signals.with_columns(
            pl.lit(None, dtype=pl.Int64).alias("horizon_s"),
            pl.lit(None, dtype=pl.Int64).alias(MATCHED_EXIT_MS),
            pl.lit(None, dtype=pl.Float64).alias("forward_trade_return_bps"),
        ).head(0)

    _require_symbols(signals)
    # A millisecond timestamp alone cannot order multiple observations of one
    # symbol. Do not let input order decide an exit or inflate the sample count.
    if signals.select("symbol", "observed_timestamp_ms").is_duplicated().any():
        raise ValueError(
            "Duplicate (symbol, observed_timestamp_ms) research keys; "
            "use a source with unambiguous observation times"
        )

    # Direct callers can provide prepared rows without going through prepare_signals.
    fields = (*QUOTE_VALUES, *(name for name in EDGE_VALUES if name in signals.columns))
    schema = signals.schema
    if not all(schema[name].is_numeric() for name in fields) or not signals.select(
        _finite_values(fields).all()
    ).item():
        raise ValueError("Prepared signals require finite, non-null numeric quote and edge values")
    # Normalize narrow/unsigned clocks before adding horizons. In particular,
    # UInt32 can wrap a future target onto an earlier, apparently exact quote.
    observed = signals["observed_timestamp_ms"]
    if not observed.dtype.is_integer():
        raise ValueError("observed_timestamp_ms must contain integer milliseconds")
    observed = observed.cast(pl.Int64, strict=False)
    if observed.null_count() or (observed <= 0).any():
        raise ValueError("observed_timestamp_ms must contain positive Int64 milliseconds")
    signals = signals.with_columns(observed).sort("observed_timestamp_ms")
    future = signals.select(
        "symbol",
        pl.col("observed_timestamp_ms").alias(MATCHED_EXIT_MS),
        *(pl.col(name).alias(f"_future_{name}") for name in QUOTE_VALUES),
    )
    _check_forward_order(future[MATCHED_EXIT_MS])
    # Python integers cannot wrap. Check every target before the first join.
    if future[MATCHED_EXIT_MS][-1] + max(horizons_s) * 1000 > MAX_MS:
        raise ValueError("Forward target exceeds the Int64 millisecond range")

    outcomes: list[pl.DataFrame] = []
    for horizon_s in horizons_s:
        entries = signals.with_columns(
            (pl.col("observed_timestamp_ms") + horizon_s * 1_000).alias("_target_timestamp_ms")
        )
        _check_forward_order(entries["_target_timestamp_ms"])
        joined = (
            entries.join_asof(
                future,
                left_on="_target_timestamp_ms",
                right_on=MATCHED_EXIT_MS,
                by="symbol",
                strategy="forward",
                tolerance=max_match_lag_ms,
                # Polars cannot check grouped keys. Both full clocks were checked above.
                check_sortedness=False,
            )
            .with_columns(
                # Downstream holding times multiply this column by 1,000.
                pl.lit(horizon_s, dtype=pl.Int64).alias("horizon_s"),
                (pl.col(MATCHED_EXIT_MS) - pl.col("_target_timestamp_ms")).alias(
                    "forward_match_lag_ms"
                ),
                ((pl.col("_future_mid") / pl.col("mid") - 1.0) * 10_000.0).alias(
                    "forward_mid_return_bps"
                ),
                (
                    pl.col("basis_bps").abs() - pl.col("_future_basis_bps").abs()
                ).alias("basis_convergence_bps"),
                pl.when(pl.col("preferred_side") == "LONG")
                .then((pl.col("_future_bid") / pl.col("ask") - 1.0) * 10_000.0)
                .otherwise((1.0 - pl.col("_future_ask") / pl.col("bid")) * 10_000.0)
                .alias("forward_trade_return_bps"),
            )
            .with_columns(
                pl.when(pl.col(name).is_finite()).then(pl.col(name)).otherwise(None).alias(name)
                for name in ("forward_trade_return_bps", "forward_mid_return_bps", "basis_convergence_bps")
            )
            .drop("_target_timestamp_ms", *FUTURE_PRICE_FIELDS)
        )
        outcomes.append(joined)

    return pl.concat(outcomes, how="vertical_relaxed").sort(
        "observed_timestamp_ms", "symbol", "horizon_s"
    )


def summarize_forward_outcomes(outcomes: pl.DataFrame) -> pl.DataFrame:
    """Aggregate forward executable returns by horizon, session, freshness, edge and side."""
    reject_ambiguous_exits(outcomes.columns)
    if outcomes.is_empty():
        return pl.DataFrame()

    aggregations: list[pl.Expr] = [
        pl.len().alias("signals"),
        pl.col("forward_trade_return_bps").count().alias("matched"),
        pl.col("gross_convergence_edge_bps").mean().alias("mean_signal_edge_bps"),
        pl.col("forward_trade_return_bps").mean().alias("mean_forward_trade_bps"),
        pl.col("forward_trade_return_bps").median().alias("median_forward_trade_bps"),
        (pl.col("forward_trade_return_bps") > 0).mean().alias("positive_rate"),
        pl.col("forward_trade_return_bps")
        .quantile(0.05, interpolation="linear")
        .alias("p05_forward_trade_bps"),
        pl.col("forward_trade_return_bps")
        .quantile(0.95, interpolation="linear")
        .alias("p95_forward_trade_bps"),
        pl.col("basis_convergence_bps").mean().alias("mean_basis_convergence_bps"),
        pl.col("reference_lag_ms").mean().alias("mean_reference_lag_ms"),
        pl.col("event_age_ms").mean().alias("mean_event_age_ms"),
    ]

    if "net_forward_trade_return_bps" in outcomes.columns:
        aggregations.extend(
            [
                pl.col("total_cost_bps").mean().alias("mean_total_cost_bps"),
                pl.col("net_forward_trade_return_bps").mean().alias("mean_net_forward_trade_bps"),
                pl.col("net_forward_trade_return_bps")
                .median()
                .alias("median_net_forward_trade_bps"),
                (pl.col("net_forward_trade_return_bps") > 0).mean().alias("net_positive_rate"),
            ]
        )

    return (
        outcomes.group_by(
            "horizon_s",
            "market_session",
            "freshness_bucket",
            "edge_bucket",
            "preferred_side",
        )
        .agg(*aggregations)
        .sort(
            "horizon_s",
            "market_session",
            "freshness_bucket",
            "edge_bucket",
            "preferred_side",
        )
    )


def analyze_file(
    input_path: str | Path,
    output_dir: str | Path,
    *,
    horizons_s: tuple[int, ...] = (1, 5, 30, 300),
    max_event_age_ms: int | None = 5_000,
    max_reference_lag_ms: int | None = None,
    max_match_lag_ms: int = 2_000,
    cost_model: CostModel | None = None,
    test_fraction: float = 0.30,
    bootstrap_resamples: int = 2_000,
    bootstrap_confidence: float = 0.95,
    bootstrap_min_dates: int = 5,
    bootstrap_seed: int = 8_723,
    thresholds_bps: tuple[float, ...] = (5.0, 10.0, 15.0, 25.0, 50.0),
    threshold_min_train_dates: int = 5,
    fdr_alpha: float = 0.05,
    walk_forward_train_dates: int = 20,
    walk_forward_test_dates: int = 5,
    walk_forward_purge_dates: int = 1,
    walk_forward_expand_train: bool = True,
    promotion_min_selected_folds: int = 3,
    promotion_min_test_market_dates: int = 10,
    promotion_min_positive_oos_fold_rate: float = 0.60,
    promotion_min_mean_oos_daily_net_bps: float = 0.0,
) -> pl.DataFrame:
    """Run the full offline research pass and persist enriched datasets."""
    source = Path(input_path)
    if cost_model is None:
        cost_model = CostModel()
    if not source.exists():
        raise FileNotFoundError(source)

    # Inference can erase fractional clocks and merge distinct symbols such as 001 and 1.
    text_columns = (*PAIR_CLOCKS, "book_update_id", "observed_at_utc", "symbol")
    with source.open("rb") as handle:
        header = pl.read_csv(handle, has_header=False, infer_schema=False, n_rows=1)
        check_capture_header(header.row(0))
        handle.seek(0)
        raw = pl.read_csv(handle, schema_overrides=dict.fromkeys(text_columns, pl.String))
    if "available_timestamp_ms" in raw.columns:
        # CSV writers can quote a missing receipt as "". Preserve every nonempty token.
        raw = raw.with_columns(pl.col("available_timestamp_ms").replace("", None))
    input_count = raw.height
    verified = _verified_samples(raw)
    unverified_count = input_count - verified.height
    del raw
    signals = _prepare_verified_signals(
        verified,
        max_event_age_ms=max_event_age_ms,
        max_reference_lag_ms=max_reference_lag_ms,
    )
    del verified
    if signals.is_empty():
        raise ValueError("No usable observations remain after checking capture availability and cleaning")

    outcomes = apply_cost_model(
        forward_outcomes(
            signals,
            horizons_s=horizons_s,
            max_match_lag_ms=max_match_lag_ms,
        ),
        cost_model,
    )
    split = chronological_holdout(outcomes, test_fraction=test_fraction)
    outcomes = split.frame
    summary = summarize_forward_outcomes(outcomes)
    holdout_summary = summarize_holdout(outcomes)
    daily_summary = daily_net_summary(outcomes)
    bootstrap_summary = date_cluster_bootstrap(
        daily_summary,
        resamples=bootstrap_resamples,
        confidence=bootstrap_confidence,
        min_dates=bootstrap_min_dates,
        seed=bootstrap_seed,
    )
    threshold_summary = threshold_stability_report(
        outcomes,
        thresholds_bps=thresholds_bps,
        min_train_dates=threshold_min_train_dates,
        fdr_alpha=fdr_alpha,
    )
    walk_forward_folds = walk_forward_threshold_report(
        outcomes,
        thresholds_bps=thresholds_bps,
        train_size_dates=walk_forward_train_dates,
        test_size_dates=walk_forward_test_dates,
        purged_size_dates=walk_forward_purge_dates,
        expand_train=walk_forward_expand_train,
        min_train_dates=threshold_min_train_dates,
        fdr_alpha=fdr_alpha,
    )
    walk_forward_summary = summarize_walk_forward(walk_forward_folds)
    promotion_gate = research_promotion_gate(
        threshold_summary,
        walk_forward_summary,
        min_selected_folds=promotion_min_selected_folds,
        min_test_market_dates=promotion_min_test_market_dates,
        min_positive_oos_fold_rate=promotion_min_positive_oos_fold_rate,
        min_mean_oos_daily_net_bps=promotion_min_mean_oos_daily_net_bps,
    )

    target = Path(output_dir)
    target.mkdir(parents=True, exist_ok=True)
    signals.write_parquet(target / "signals.parquet")
    outcomes.write_parquet(target / "forward_outcomes.parquet")
    summary.write_csv(target / "forward_summary.csv")
    holdout_summary.write_csv(target / "holdout_summary.csv")
    daily_summary.write_csv(target / "daily_net_summary.csv")
    bootstrap_summary.write_csv(target / "bootstrap_ci.csv")
    threshold_summary.write_csv(target / "threshold_stability.csv")
    walk_forward_folds.write_csv(target / "walk_forward_folds.csv")
    walk_forward_summary.write_csv(target / "walk_forward_summary.csv")
    # A rerun produces newly available research, even when all inputs are historical.
    latest_observation = _latest_observation(signals)
    gate_available_at = max(datetime.now(UTC), latest_observation).isoformat()
    if not promotion_gate.is_empty():
        promotion_gate = promotion_gate.with_columns(pl.lit(gate_available_at).alias("available_at"))
    promotion_gate.write_csv(target / "promotion_gate.csv")
    (target / "analysis_config.json").write_text(
        json.dumps(
            {
                "input": str(source),
                "input_observations": input_count,
                "unverified_or_late_observations": unverified_count,
                "usable_observations": signals.height,
                "horizons_s": horizons_s,
                "max_event_age_ms": max_event_age_ms,
                "max_reference_lag_ms": max_reference_lag_ms,
                "max_match_lag_ms": max_match_lag_ms,
                "taker_fee_bps_per_side": cost_model.taker_fee_bps_per_side,
                "slippage_bps_per_side": cost_model.slippage_bps_per_side,
                "short_borrow_bps_per_day": cost_model.short_borrow_bps_per_day,
                "short_borrow_time_basis": "matched_exit_minus_observation_ms",
                "test_fraction": test_fraction,
                "holdout_cutoff_market_date": split.cutoff_date,
                "label_endpoint_column": MATCHED_EXIT_MS,
                "holdout_purged_labels": outcomes["sample"].eq("PURGED").sum(),
                "train_market_dates": split.train_dates,
                "test_market_dates": split.test_dates,
                "bootstrap_resamples": bootstrap_resamples,
                "bootstrap_confidence": bootstrap_confidence,
                "bootstrap_min_dates": bootstrap_min_dates,
                "bootstrap_seed": bootstrap_seed,
                "thresholds_bps": thresholds_bps,
                "threshold_min_train_dates": threshold_min_train_dates,
                "fdr_alpha": fdr_alpha,
                "walk_forward_train_dates": walk_forward_train_dates,
                "walk_forward_test_dates": walk_forward_test_dates,
                "walk_forward_purge_dates": walk_forward_purge_dates,
                "walk_forward_expand_train": walk_forward_expand_train,
                "promotion_min_selected_folds": promotion_min_selected_folds,
                "promotion_min_test_market_dates": promotion_min_test_market_dates,
                "promotion_min_positive_oos_fold_rate": promotion_min_positive_oos_fold_rate,
                "promotion_min_mean_oos_daily_net_bps": promotion_min_mean_oos_daily_net_bps,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return summary


def _parse_thresholds(raw: str) -> tuple[float, ...]:
    thresholds = tuple(float(item.strip()) for item in raw.split(",") if item.strip())
    if not thresholds or any(value <= 0 for value in thresholds):
        raise argparse.ArgumentTypeError("thresholds must be positive comma-separated bps values")
    return thresholds


def _parse_horizons(raw: str) -> tuple[int, ...]:
    horizons = tuple(int(item.strip()) for item in raw.split(",") if item.strip())
    if not horizons or any(value <= 0 for value in horizons):
        raise argparse.ArgumentTypeError("horizons must be positive comma-separated seconds")
    return horizons


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Analyze collected bStocks basis observations and forward executable returns"
    )
    parser.add_argument("--input", default="data/stream_basis.csv")
    parser.add_argument("--output-dir", default="data/research")
    parser.add_argument("--horizons", type=_parse_horizons, default=(1, 5, 30, 300))
    parser.add_argument("--max-event-age-ms", type=int, default=5_000)
    parser.add_argument("--max-reference-lag-ms", type=int)
    parser.add_argument("--max-match-lag-ms", type=int, default=2_000)
    parser.add_argument("--taker-fee-bps-per-side", type=float, default=10.0)
    parser.add_argument("--slippage-bps-per-side", type=float, default=0.0)
    parser.add_argument("--short-borrow-bps-per-day", type=float, default=0.0)
    parser.add_argument("--test-fraction", type=float, default=0.30)
    parser.add_argument("--bootstrap-resamples", type=int, default=2_000)
    parser.add_argument("--bootstrap-confidence", type=float, default=0.95)
    parser.add_argument("--bootstrap-min-dates", type=int, default=5)
    parser.add_argument("--bootstrap-seed", type=int, default=8_723)
    parser.add_argument(
        "--thresholds-bps",
        type=_parse_thresholds,
        default=(5.0, 10.0, 15.0, 25.0, 50.0),
    )
    parser.add_argument("--threshold-min-train-dates", type=int, default=5)
    parser.add_argument("--fdr-alpha", type=float, default=0.05)
    parser.add_argument("--walk-forward-train-dates", type=int, default=20)
    parser.add_argument("--walk-forward-test-dates", type=int, default=5)
    parser.add_argument("--walk-forward-purge-dates", type=int, default=1)
    parser.add_argument(
        "--walk-forward-rolling",
        action="store_true",
        help="Use a fixed rolling train window instead of an expanding one",
    )
    parser.add_argument("--promotion-min-selected-folds", type=int, default=3)
    parser.add_argument("--promotion-min-test-market-dates", type=int, default=10)
    parser.add_argument("--promotion-min-positive-oos-fold-rate", type=float, default=0.60)
    parser.add_argument("--promotion-min-mean-oos-daily-net-bps", type=float, default=0.0)
    return parser


def main() -> None:
    args = _parser().parse_args()
    summary = analyze_file(
        args.input,
        args.output_dir,
        horizons_s=args.horizons,
        max_event_age_ms=args.max_event_age_ms,
        max_reference_lag_ms=args.max_reference_lag_ms,
        max_match_lag_ms=args.max_match_lag_ms,
        cost_model=CostModel(
            taker_fee_bps_per_side=args.taker_fee_bps_per_side,
            slippage_bps_per_side=args.slippage_bps_per_side,
            short_borrow_bps_per_day=args.short_borrow_bps_per_day,
        ),
        test_fraction=args.test_fraction,
        bootstrap_resamples=args.bootstrap_resamples,
        bootstrap_confidence=args.bootstrap_confidence,
        bootstrap_min_dates=args.bootstrap_min_dates,
        bootstrap_seed=args.bootstrap_seed,
        thresholds_bps=args.thresholds_bps,
        threshold_min_train_dates=args.threshold_min_train_dates,
        fdr_alpha=args.fdr_alpha,
        walk_forward_train_dates=args.walk_forward_train_dates,
        walk_forward_test_dates=args.walk_forward_test_dates,
        walk_forward_purge_dates=args.walk_forward_purge_dates,
        walk_forward_expand_train=not args.walk_forward_rolling,
        promotion_min_selected_folds=args.promotion_min_selected_folds,
        promotion_min_test_market_dates=args.promotion_min_test_market_dates,
        promotion_min_positive_oos_fold_rate=args.promotion_min_positive_oos_fold_rate,
        promotion_min_mean_oos_daily_net_bps=args.promotion_min_mean_oos_daily_net_bps,
    )
    print(summary)


if __name__ == "__main__":
    main()
