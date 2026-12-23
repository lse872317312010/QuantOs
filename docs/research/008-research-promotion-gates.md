# Research 008 — explicit research promotion gates

## Motivation

A research pipeline should not rely on visually scanning CSV files and deciding after the fact which
result "looks good." Promotion criteria must be written down before deployment decisions and should
be machine-readable.

## Inputs

The gate combines:

- Research 006 TRAIN-only threshold stability and FDR screening;
- Research 007 repeated walk-forward out-of-sample evidence.

No TEST result can override a TRAIN rejection.

## Default states

`REJECTED_TRAIN`
: the candidate failed the TRAIN-only stability/FDR screen.

`INSUFFICIENT_WALK_FORWARD`
: the TRAIN candidate has no repeated walk-forward evidence yet.

`INSUFFICIENT_OOS_HISTORY`
: the history falls short of the minimum folds or dates, or a required OOS measurement is missing,
  non-finite, or outside the valid range for a fold rate. A missing TRAIN selection flag is handled
  as `REJECTED_TRAIN`.

`OOS_WEAK`
: enough OOS history exists, but average net economics or positive-fold rate misses the configured
  threshold.

`RESEARCH_CANDIDATE`
: the configured research gates are met. This state is deliberately not called "production ready."

Default numerical gates:

    selected folds >= 3
    total OOS market dates >= 10
    positive OOS fold rate >= 60%
    mean OOS daily net return > 0 bps

All thresholds are CLI-configurable and persisted into analysis_config.json.

## Output

    data/research/promotion_gate.csv

## Reading a saved gate

The writer sets `available_at` to the later of the UTC generation clock and
the last usable observation across all symbols. For a verified ISO capture
it uses the full microsecond instant, even when several symbols share the
last millisecond. Missing ISO clocks use the original millisecond key.
[Forward matching](003-forward-outcomes.md) still uses milliseconds.

If the analysis clock lagged behind the latest input, earlier reports could
appear up to 999 microseconds before the capture. Preserve those originals,
set the affected results aside and regenerate in a new directory. The
[boundary test](../../tests/test_research_capture_time.py) reads the report
one microsecond before availability and again at that instant. This check
cannot establish the accuracy of the host clock or the time of distribution.

The evidence provider selects one session, side, positive whole-second horizon
and exact positive threshold. Thresholds must round-trip through the report's
Float64 decimal representation. Equivalent spellings such as `10.0` and `1e1`
match. A candidate may only give direction for `LONG` or `SHORT`.
Duplicate cells are ambiguous. The selected
`available_at` must include seconds and a UTC offset (`Z` or `±HH:MM`). Extra
fractional digits beyond microseconds must be zero. A future row contributes
no evidence until its UTC availability time.

For a visible row, reported metrics must be finite. Fold and date counts must
be nonnegative integers. The positive fold rate and FDR q-value must lie in
the inclusive range 0 to 1. A missing candidate rate still defaults to 0.8.
Invalid values cause a provider error. Preserve the CSV and regenerate
affected reports from verified inputs in a new directory.

## Non-meaning of RESEARCH_CANDIDATE

This state does not authorize live capital. It only means the statistical research pipeline has
enough evidence to justify the next validation stage: execution simulation, fill/slippage stress,
capacity/liquidity checks, shadow trading and operational controls.
