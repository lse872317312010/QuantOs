# Research 003 — forward executable outcomes

## Objective

The collector now produces basis observations. The next question is not whether basis exists, but
whether a measured edge predicts a realizable future outcome after crossing the spread.

This module keeps the project in research mode: no order placement, position management or
production backtest engine is introduced.

## Session labels

US-equity sessions are derived from exchange_calendars using XNYS. That upstream supplies valid
sessions, holidays and regular-session open/close times.

For each valid session we classify:

- PRE: 04:00 America/New_York until the actual session open;
- REGULAR: actual XNYS open through actual XNYS close;
- AFTER: actual close until 20:00 America/New_York;
- CLOSED: all remaining time, including weekends and exchange holidays.

Using the actual close means early-close days are handled without hard-coding 16:00.

## Pair availability for offline CSV research

The CSV reader preserves the decimal text of the observation, availability,
reference event, reference lag and both receipt ages until it checks for nonnegative whole
milliseconds. Zero-only fractions are allowed. An explicit availability time
must be no later than sampling. Only a missing value can use the legacy stream
update ID fallback. If the reference event column exists, each row needs a
valid timestamp and the recorded lag must equal sample time minus event time.
For every row, including older inputs without an event column, require
`reference_receive_age_ms <= reference_lag_ms <= observed_timestamp_ms`.
The book receipt must also be at or after the Unix epoch.
For example, a reference received 20 ms before sampling cannot be based on an
event only 10 ms before sampling. Increasing the permitted age or waiting for
a later exit leaves that conflict unresolved.

For CSV input, `analyze_file` treats an empty `available_timestamp_ms` field
as missing whether the writer leaves it bare or quotes it as `""`. The legacy
fallback still requires a valid stream update ID. Whitespace, `null` and `nan`
remain invalid receipt values. For in-memory frames, use a null for a missing
receipt. An explicit empty string there remains invalid.

The analysis excludes late, invalid or conflicting rows from both entries and
exits and counts them once in `unverified_or_late_observations`. It keeps the
existing match tolerance. Preserve the source and rerun affected analyses into
a new directory. Previously saved signals or floating-point inputs may have
lost precision. Rebuild from the original CSV before passing prepared rows
to `forward_outcomes`. This historical analysis uses millisecond sample keys.
Use the [catalog](../architecture/analytical-data-plane.md) for exact receipt
queries including the ISO timestamp.

When `observed_at_utc` is present, the analysis compares that instant in UTC
with `observed_timestamp_ms` after truncating to milliseconds. It retains the
original text. The collector's ISO timestamp needs a `Z` or `±HH:MM` offset.
Invalid dates, leap seconds, nonzero digits beyond microseconds and conflicting
sample times exclude the row even with a valid stream ID. Additional trailing
zeros are lossless. Missing or blank ISO values leave the existing availability
checks in force. Rerun from the original CSV to recheck prior signal and exit files.

## Forward matching

Preserve `symbol` as a nonblank string. CSV inference could previously turn
`001` into `1` and select a different instrument's exit. A later cast cannot
recover the original key. Rebuild affected runs from verified raw observations
in a new directory. The [catalog importer](../architecture/analytical-data-plane.md)
and research reader check original header names before duplicates can be renamed.
Use the collector's exact optional clock names. Invalid symbols stop the batch
before filtering, even when a quote would have been too old for analysis.

For a signal at timestamp t and horizon H, the analysis finds the first same-symbol observation
at or after t + H. The match must be no more than max_match_lag_ms after the requested target.
This prevents a 1-second outcome from silently matching a quote many minutes later across a data
gap.

For prepared inputs, `observed_timestamp_ms` must contain positive integer UTC
milliseconds. Two symbols can share a time. Repeated times for one symbol stop
the run because arrival order cannot establish which quote to use. The matcher
sorts the input once by time and reuses those exits across horizons. Before
the grouped Polars join it checks adjacent exit and target times for reversals,
including across chunks. Results remain ordered by observation time, symbol
and horizon. An unmatched entry keeps a null exit and return.

Use original observations as input. Forward labels, matched prices and times,
target times, horizons, split assignments and modeled costs are reserved for
the analysis that generates them. A filtered copy of earlier outcomes can
otherwise pair a new exit price with an older timestamp or reuse an old price.
Either can distort a return, a holding cost or the date of a validation boundary.

Check old outcome tables for `_future_timestamp_ms_right`, `_future_bid_right`,
`_future_ask_right`, `_future_mid_right` and `_future_basis_bps_right`.
Polars can add these names when a matched column already exists in the input.
The original calculation cannot be recovered safely by deleting or renaming a
column. Preserve the old table and derived reports, set them aside and rebuild
from verified captures in a fresh directory. If only an aggregate or a subset
of columns survives, the absence of these names cannot establish provenance.

The [boundary checks](../../src/bstocks_alpha/validation.py) also apply to
tables retaining just the mid-price return or the change in absolute basis.
The [CSV regression](../../tests/test_research.py) exercises a 500 ms delay
that puts the matched exit exactly on the next New York market date. The row
is retained for audit and purged from training in the holdout and rolling fold.

Each horizon is a positive whole number of seconds. The allowed delay is a
nonnegative whole number of milliseconds. All observation times, target times
and delays must fit signed 64-bit milliseconds. The output uses 64-bit integers
for `horizon_s` so converting a long horizon to milliseconds preserves its value.
Earlier runs with narrow or unsigned clocks could select a past quote after
integer overflow. A 30-day horizon stored as a 32-bit integer could also leave
a matched short without its borrow cost. Preserve those outputs and rerun from
the verified original CSV into a new directory before using affected results.

Research observations need finite bid, ask, mid, basis and all three convergence
edge values. The CSV analysis drops rows with missing or non-finite values before
assigning a side or edge bucket. A later valid exit can match only within the
original time tolerance. If every row is filtered, the run stops before writing
output. Raw captures and earlier reports can be retained for replay in a new directory.

Code passing prepared rows directly to `forward_outcomes` must supply finite
quote values and finite values for any convergence edge columns it provides.
If a return calculation on finite prices overflows, the label is null and the
matching delay remains available for audit.

Default horizons:

    1s, 5s, 30s, 300s

## Executable return convention

If the signal's preferred side is LONG:

    forward_trade_return = future_bid / entry_ask - 1

If the preferred side is SHORT:

    forward_trade_return = 1 - future_ask / entry_bid

These metrics cross both the entry and exit spread. They are still gross of fees, slippage,
financing and borrow availability.

We also record:

    forward_mid_return_bps
    basis_convergence_bps = abs(entry_basis) - abs(future_basis)
    forward_match_lag_ms

Positive basis_convergence_bps means the absolute basis moved closer to zero.

## Freshness

The pipeline uses:

    event_age_ms = max(book_age_ms, reference_receive_age_ms)

The default analysis removes observations where event_age_ms exceeds 5 seconds. Reference engine
lag is not removed by default because long lags outside regular US-equity hours may be an
important regime rather than data corruption.

## Outputs

Run:

    pip install -e '.[research]'
    bstocks-analyze --input data/stream_basis.csv

Outputs are written to data/research:

    signals.parquet
    forward_outcomes.parquet
    forward_summary.csv

The summary groups outcomes by:

    horizon
    US-equity market session
    stream freshness bucket
    gross edge bucket
    preferred side

The first statistical question is whether larger gross edge buckets retain positive executable
forward returns after entry/exit spread crossing. Fees and slippage must be added before treating
any result as alpha.
