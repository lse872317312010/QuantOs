# Research 002 — continuous book/reference collection

## Why WebSocket now

The REST scanner is useful for spot checks, but basis persistence and mean reversion require a
time series. Binance already provides official WebSocket Streams for both individual-symbol
bookTicker and referencePrice, so this project does not implement its own WebSocket protocol.

For each discovered bStock we subscribe to two official streams:

    <symbol>@bookTicker
    <symbol>@referencePrice

The collector samples the latest paired state at a configurable interval and writes the same
BasisObservation schema used by the REST scanner.

## Rate-limit design

Binance documents a maximum of 1024 streams on a single connection and a 5-message-per-second
incoming control-message limit. The collector therefore:

- rejects universes requiring more than 1024 streams;
- spaces subscription requests by 0.30 seconds by default;
- refuses a subscription delay below 0.25 seconds;
- sends one `LIST_SUBSCRIPTIONS` request after the last delay on the same connection;
- closes the connection as a unit instead of sending a burst of unsubscribe requests.

Before subscribing, the collector registers connection callbacks. SDK 14.0.0 and
15.1.0 report `open` immediately for each connected socket. A missing callback
interface, empty socket list or missing opening signal stops the run with
`callbacks_unavailable`. Use an SDK that reports connection events before retrying.

The collector prints `subscribed` only when the server lists exactly the requested pairs
of streams, in any order. A missing, extra or malformed entry, an error in the control
reply or a missing confirmation stops startup with `subscription_failed`.

An SDK `reconnect` or `close` during startup or sampling ends the run with a
`ConnectionError`. A replacement can delay or suppress the old socket's close event.
The collector stops writing samples as soon as it receives the reconnect event, even
when both cached prices are still fresh. Cleanup reports any remaining callback counts.
Resume with a new collection to confirm subscriptions again and get fresh messages
on both feeds. A standalone `error` is logged because the SDK can reject an individual
message while the connection remains usable.

This is a one-time subscription check. It cannot prove that a feed will send data or that
it remained connected. SDK 14.0.0 and 15.1.0 default to a 20-second wait for this control
reply. That timeout does not cover discovery, connection setup or the pacing delays.
The earlier sessions recorded in #62 predate this check.

## Timing fields

Streaming observations add:

- book_age_ms: sample time minus local receipt time of the latest bookTicker;
- reference_receive_age_ms: sample time minus local receipt time of the latest referencePrice;
- book_update_id: Binance bookTicker update ID when present;
- reference_lag_ms: sample time minus Binance engine timestamp at which the reference was valid.

The streaming collector tracks ordering separately for each symbol and feed. After observing a
book update ID, it accepts only strictly larger IDs (gaps are allowed). An unnumbered book can
be used until the first numbered update. For reference prices, the validity timestamp must
advance and must not be ahead of local receipt. A receipt clock that moves backwards cannot
replace the last accepted message on that feed. Repeated or older keys, including conflicting
prices at the same key, preserve the last accepted quote and its original receipt time. A newer
key refreshes the feed even when the price stays flat. Accurate receiver time matters: reference
updates ahead of the receiver are discarded until clocks agree. These rules apply within one
collector run. Existing sampled files retain their recorded values.

Local receipt times use integer nanoseconds rounded down to milliseconds.
Update IDs must fit the nonnegative range of a signed 64-bit integer. A larger ID counts as
`invalid_value` and cannot block later valid updates. For each symbol and feed, the collector
remembers the latest valid local receipt time even when it rejects the payload. Only accepted
updates set quote ages. A sample earlier than either receipt or the previous UTC sample is
skipped for that symbol. An in-order sample attempt bounds later receipts on both feeds,
including a feed that was missing at that attempt. Once the clock catches up, a newer key can
be accepted at the same millisecond. These checks cannot repair previously captured files.

## Reading callback counts

Save stdout alongside the CSV. Each nonempty `ws_quality=` JSON line contains the UTC
report time and counts for `book` and `reference` across all subscribed instruments.
Add the lines for session totals. A report covers callbacks since the previous report
(or startup), including unpaired feeds. Sampling flushes the counts before writing the
CSV. Cleanup flushes any remainder, even on a premature close. Empty intervals emit
nothing. A log from a collector without this feature has **unknown** rejection counts.

Each SDK callback has one outcome:

- `accepted` replaces the current state for that feed. Multiple updates may precede a sample.
- `unavailable` records a [reference price event](https://github.com/binance/binance-spot-api-docs/blob/master/web-socket-streams.md#reference-price-streams)
  with an explicit null price and a new, valid engine timestamp. Pairing stops for that
  symbol until a valid price arrives with a strictly later engine timestamp. A late
  replay cannot bridge the gap. An omitted price or timestamp is a missing field.
- `duplicate` repeats a key and its quoted prices. `conflict` changes prices at the same key.
- `out_of_order` has an older key. `missing_update_id` follows a numbered book without an ID.
- `clock_rollback` precedes the previous receipt. `future_timestamp` is a reference valid
  after receipt.
- `missing_field` lacks a required field. `invalid_value` includes malformed keys, nonpositive
  or nonfinite prices, crossed books and prices that overflow the midpoint calculation.
- `symbol_mismatch` identifies a message for another instrument on a named subscription.
  It cannot advance either instrument's receipt clock.

Rejected updates preserve both the previous value and receipt time. These counts exclude
messages lost before the callback or rejected by the SDK. They do not measure network loss.
Check connection events and sample ages separately. Reports contain no raw messages.

An unavailable reference leaves a gap in new paired rows. It does not rewrite earlier
observations or insert a cancellation row. A CSV alone cannot explain an interval with
no samples. Retain the callback log alongside it. Earlier versions counted null prices
as missing fields and could continue pairing the previous price. Preserve those captures
and mark affected windows unverified when the original events are unavailable.
Run `pytest -q tests/test_stream_reference_gap.py` for the SDK decoder and recovery checks.

## Checking reception

Use a new file for each check. Select all requested symbols in one comma-separated
`--symbols` argument. Repeating the option is an error.

    bstocks-stream --symbols SPYBUSDT --duration-seconds 180 --sample-seconds 2 \
      --check-receipts --csv data/check.csv >check.log 2>check.err

The CLI prints a `ws_result=` JSON line per symbol after a normal shutdown. With
`--check-receipts`, it also prints `ws_receipt=` per symbol at every sample, including
silent intervals. The result repeats the last sample. It excludes callbacks during
cleanup and rows from earlier sessions. Check the process status as well as the log.

| CLI exit | Meaning for a completed sampling window |
| --- | --- |
| 0 | Each symbol wrote at least one pair. With `--check-receipts`, each also wrote a fresh pair at the final sample. |
| 3 | One or more symbols wrote no pairs this run. Earlier versions could exit 0. |
| 4 | Every symbol wrote a pair, but the requested final freshness check failed. |

Startup, transport, write or cleanup failures can terminate collection before any
result. Treat those runs as incomplete. The Python `collect_stream` API returns
the final list of receipts on normal completion. Its `report_receipts=True` option
enables interval output. Python callers evaluate the results themselves.

Read each symbol's `book_accepted` and `reference_accepted` as cumulative counts of
accepted price updates through `observed_at_utc`. Rejections and null references do
not increment them. `written` describes the current sample. `rows_written` counts
successful CSV appends for the symbol in this session, including cached pairs.
`fresh_rows` counts the fresh subset. One sample may cover many callbacks or none.
Compare consecutive counts to identify new arrivals. Keep the log with the CSV.

- `FRESH` and `STALE` describe written samples. As in catalog replay, a book age
  (`book_age_us`) or reference engine lag (`reference_lag_us`) **above** three seconds
  is stale. `reference_receive_age_us` measures local receipt age separately.
  The limit is independent of the sampling interval. A recently received reference
  can already be stale. Missing times are null.
- `MISSING_BOOK`, `MISSING_REFERENCE`, `MISSING_BOTH` and `REFERENCE_UNAVAILABLE` identify
  gaps. `CLOCK_ROLLBACK` and `NOT_WRITTEN` flag a skipped sample. `NO_SAMPLE` means
  that collection ended before any sample attempt.

Binance [bookTicker](https://github.com/binance/binance-spot-api-docs/blob/master/web-socket-streams.md#individual-symbol-book-ticker-streams)
publishes when a best price or quantity changes. Silence alone cannot distinguish
an unchanged book from a delivery gap. A fresh final sample cannot prove continuous
coverage, zero packet loss or a running service after shutdown. See
`tests/test_stream_receipt_status.py` for split feeds, stale values and I/O failures.

## Run

    bstocks-stream --symbols SPYBUSDT,NVDABUSDT --duration-seconds 600

Omitting `--symbols` selects all eligible pairs. An explicit empty list is an error.
For one symbol, discovery requests that symbol's metadata. For several, it filters the
trading list before querying the requested calculations. An external calculation must
identify the same symbol. Duplicate candidates, missing requested symbols and a scan with
no eligible pairs stop collection before WebSocket setup.

Use `--discovery-timeout-ms 12000` to allow a slower REST response. This value applies
to each discovery request. All durations and delays must be finite. Sampling duration
starts after subscription.

With an existing HTTP(S) gateway configured in `WSS_PROXY`, add `--use-wss-proxy` to pass
that origin to the official SDK. Supply a host without credentials, query, fragment or
path beyond an optional trailing slash. Omit the port for the default or choose 1–65535.
Capture stdout with the CSV. `discovery_started` and `discovery_failed` describe metadata
lookup, `connect_requested` precedes the handshake, and `open` is the SDK's observation
of a connection. Use `cleanup_requested` to identify a local shutdown before `close`.
Capture ends when SDK cleanup returns. Cancellation during the close handshake waits for
the SDK to close its session before reaching the caller. A failed cleanup log write
does not skip that close attempt. During connection replacement, the SDK may emit
a delayed close after that boundary. The collector leaves that close unrecorded so it
cannot enter a subsequent session. A cleanup request alone does not confirm a close.
Keep stderr separate. SDK diagnostics and uncaught exceptions can contain upstream messages
or paths. Review all logs locally before any authorized sharing.

Default output:

    data/stream_basis.csv

A duration <= 0 keeps sampling until the process stops or the SDK signals close or reconnect.
The sample clock starts after subscription confirmation. The collector schedules each
interval from that monotonic start time so writing the previous row does not add a delay
to every subsequent interval. Intervals below the clock resolution use that resolution.
Each row records its actual UTC observation time, even when a timer fires late.

If the collector is still busy when a sampling time passes, it skips that time. It never
backfills missed samples. A positive duration caps the last wait at the remaining time,
so the window can end with a partial interval. File writes and SDK cleanup can take
additional time. Callback counts and row counts can differ even with both feeds active.
Earlier versions waited a full interval after every write. Preserve those original times.

## Next step

Do not trade from this collector. Accumulate data first, then estimate:

1. edge survival after fees and slippage;
2. forward returns at 1s / 5s / 30s / 5m horizons;
3. behavior by US-equity market regime;
4. sensitivity to book/reference event age.
