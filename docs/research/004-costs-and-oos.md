# Research 004 — costs and chronological holdout

## Why this stage exists

Gross executable returns already cross the observed entry and exit spread. They still overstate
what a strategy can earn because trading fees, unobserved slippage, financing and short-borrow
costs remain.

This stage adds explicit cost assumptions and separates market dates chronologically so results
are not evaluated only on the same dates used to inspect the signal.

## Cost model

The model is additive in basis points:

    total_cost_bps =
        2 * taker_fee_bps_per_side
        + 2 * slippage_bps_per_side
        + short_borrow_bps_per_day * matched_holding_ms / 86400000  # SHORT only

    net_forward_trade_return_bps =
        gross_forward_trade_return_bps - total_cost_bps

Spread is not deducted again: the gross forward return already enters at the current ask for LONG
or current bid for SHORT and exits at the future opposite side of the book.

Financing runs from the entry observation to the matched exit quote. A one-second target
filled 1.5 seconds late incurs 2.5 seconds of modeled short borrow. Older labels can recover
this duration from their recorded match lag. A missing or inconsistent duration leaves
positive-rate short costs and net returns null. Unmatched labels stay in coverage counts with
null total cost. A matched long or a zero borrow rate incurs zero borrow.

For historical labels, both recorded endpoints take precedence. If the lag is absent
or null, those endpoints suffice. A supplied lag must agree exactly. With only a lag,
the holding time is the positive whole-second horizon in milliseconds plus the
nonnegative whole-millisecond lag. If one endpoint survives, reconstructing the other
must stay within the nonnegative signed 64-bit millisecond range. The same bound
applies to all recorded clocks and durations.

The calculation widens integers before arithmetic. A narrow integer could previously
turn an early exit into a valid hold or a long delay into negative borrow. Legacy
floating-point clocks must be whole and distinguish adjacent integers (below
`2^24` for Float32 or `2^53` for Float64). An invalid lag cannot stand in for a null.

The run configuration records `short_borrow_time_basis`. Preserve previous outputs that used
the requested horizon. Recompute affected short-cost comparisons from the original observations
in a separate output directory before using them for validation.

The default taker fee assumption is 10 bps per side. This corresponds to the Binance regular-user
standard Spot taker rate of 0.100% observed on the Binance fee page on 2026-09-30. Actual fees can
be lower or different because of VIP tier, BNB fee payment, symbol promotions, jurisdiction or
future fee changes. Always override the parameter with the account's actual applicable fee before
drawing trading conclusions.

Slippage defaults to zero so it remains a visible sensitivity parameter rather than an invented
number. Short borrow also defaults to zero until actual availability and financing terms are
measured.

Example:

    bstocks-analyze \
        --input data/stream_basis.csv \
        --taker-fee-bps-per-side 10 \
        --slippage-bps-per-side 2 \
        --short-borrow-bps-per-day 5

## Chronological holdout

Rows are never randomly split. Each observation receives market_date in America/New_York. Unique
market dates are sorted and the earliest 70% are TRAIN while the latest 30% are TEST by default.

For each matched return, the actual exit observation is stored in `_future_timestamp_ms`.
TRAIN requires that exit to precede midnight in America/New_York on the first TEST date.
An exit exactly at midnight is excluded even if the nominal target preceded midnight.
The full outcome stays in Parquet with `sample=PURGED`. Holdout statistics, daily estimates,
bootstrap and threshold selection exclude those rows. Unmatched observations retain their
sample and a null return for coverage. The full-history forward summary is exploratory and
includes all matches.

If fewer than two market dates are present, rows are labeled UNSPLIT instead of pretending that an
out-of-sample test exists.

Change the holdout fraction with:

    --test-fraction 0.30

## Outputs

The forward outcome Parquet now contains:

    round_trip_fee_bps
    round_trip_slippage_bps
    borrow_cost_bps
    total_cost_bps
    net_forward_trade_return_bps
    market_date
    sample

Additional outputs:

    data/research/holdout_summary.csv
    data/research/analysis_config.json

analysis_config.json records the cost assumptions, cutoff date, endpoint column and number of
purged labels. To review an older run, preserve its artifacts and rerun `bstocks-analyze` on
the original collection into a fresh output directory. Compare the holdout, daily/bootstrap,
threshold, walk-forward and promotion outputs before using them. A current promotion CSV
records its availability in UTC. The evidence provider rejects undated older gates and omits a
gate from reviews preceding its availability. Missing original inputs leave the run unverified.

## Interpretation

A candidate edge is not interesting merely because gross forward return is positive. The stronger
condition is:

1. mean and median net forward return remain positive after realistic cost sensitivity;
2. the result persists in TEST market dates;
3. it is not driven only by stale book/reference states;
4. the result survives across more than one market-session regime or has an economically coherent
   reason to be regime-specific.

The next stage should estimate uncertainty and stability rather than immediately promote a
positive mean to live trading.
