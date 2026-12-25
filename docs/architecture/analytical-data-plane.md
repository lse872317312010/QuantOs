# Analytical data plane

## Purpose

The data plane gives every later QuantOs layer a common point-in-time view of market information.
It is intentionally analytical rather than execution-oriented.

## Upstream boundary

QuantOs does not implement a database engine, Parquet reader or full trading-engine instrument
model.

- DuckDB supplies local catalog/query execution.
- Parquet remains the immutable analytical dataset format.
- Exchange/vendor adapters preserve native payloads outside the canonical core.
- Rich trading semantics can map to upstream engines such as NautilusTrader if later required.

The core contract remains thin enough to support non-tradable reference series and future
fundamental/event datasets in addition to market instruments.

## Canonical identity

`Instrument.instrument_id` should be stable within QuantOs. The recommended market convention is:

    {normalized-symbol}.{venue}

The source-native symbol remains available separately as `raw_symbol`.

## Time semantics

Every normalized market event has:

- `ts_event`: when the source says the event occurred;
- `ts_received`: when QuantOs received the event.

Both timestamps must be timezone-aware.

Point-in-time analytical queries use an explicit `as_of` timestamp and only return rows at or
before it.

Both the event clock and the source's availability clock must be at or before that cutoff.
The catalog uses `ts_received` by default. An adapter may name another timezone-aware column
in `DataSource.metadata["availability_column"]`. A local observation can use its event clock
for both only when the producer establishes that the clocks coincide. A source without a
verifiable clock yields an explicit unavailable report. For the same event time the newest
eligible version wins. Sources with same-instant revisions can register a `sequence_column`
to order those versions.

The bStocks adapter uses the completed pair as the availability of derived CSV fields.
The reference event has its vendor timestamp. For bookTicker, the book timestamp is the local
receipt reconstructed from sample time and book age. Sampling an unchanged book preserves
its age. The health report measures quote age. Connection status requires separate telemetry.

The [bStocks importer](../../src/bstocks_alpha/data_plane.py) treats each symbol as
an exact, nonblank string. Values such as `1.0` and `1` identify different instruments.
Each CSV field needs a unique, nonempty header. Use the collector's exact spellings
for `observed_at_utc`, `available_timestamp_ms`, `reference_timestamp_ms` and
`book_update_id` so that an explicit receipt cannot be mistaken for a missing one.
The importer computes `capture_sequence`, `ts_observed_ms`, `known_ms`, `ts_capture`,
`instrument_id`, `ts_book`, `ts_reference` and `ts_available`. Supplying one of these
names in any ASCII case stops the import before either feed is published.

Earlier imports could merge text keys through numeric or Boolean inference, or
publish a late quote early when an input column shadowed a computed clock.
Keep the affected catalog and files for audit. Verify the original CSV header
and both feeds, then import into a new directory and catalog before reusing
the data. The [paired import tests](../../tests/test_bstocks_data_plane.py)
cover failure with a previously registered pair and the exact availability cut.

The reference price must already be valid at its local receipt time,
`observed_timestamp_ms - reference_receive_age_ms`. Equality is valid. A slow
receiver clock can make this check fail. The REST scanner records a per-symbol
failure, and stream sampling skips the inconsistent pair. On CSV import, both
Parquet rows retain their capture sequence with null availability. A later sample
or publication time cannot repair the original receipt. Earlier valid observations
keep aging. A consistent pair published late still appears at its actual availability.
The original decimal text of the derived reference lag must represent a whole
nonnegative millisecond value equal to the sample time minus reference event time.
A malformed or missing lag value becomes null in Parquet. A mismatched lag or
book receipt before the Unix epoch also prevents publication of both rows.
Preserve older catalogs and rebuild from the original CSV in a fresh directory.

### Replaying existing captures

1. Preserve the original CSV, Parquet, research outputs and journal. Register the CSV into
   a fresh catalog and directory, for example
   `bstocks-register-data --input data/stream_basis.csv --catalog data/replay.duckdb --output-dir data/replay`.
2. New collectors stamp `available_timestamp_ms` after both inputs exist. The legacy
   WebSocket collector's integer `book_update_id` identifies a stream observation that was
   already received at sampling. Old REST batches recorded time before per-symbol responses.
   Rows with neither a verified pair time nor a stream update ID remain archived and
   unavailable for historical decisions. Re-exporting such rows cannot recover their clock.
   The catalog takes the later of the established availability and `observed_at_utc` at
   its original precision. The latter must include a UTC offset and agree with
   `observed_timestamp_ms` after truncation to milliseconds. If the field is absent,
   empty or contains only ASCII spaces, a verified pair uses the millisecond sample time.
   The importer trims surrounding ASCII spaces and requires `YYYY-MM-DD`, one `T` or space,
   `HH:MM:SS` with optional fractional seconds, then `Z` or `±HH:MM`. Hours range from 00
   to 23 and minutes and seconds from 00 to 59. The same limits apply to offsets.
   Invalid dates, times such as `24:00:00`, offsets such as `+00:60` and mismatched
   clocks leave both records unavailable. DuckDB stores timestamps to microsecond
   precision. A nonzero digit beyond six fractional places would move the capture
   earlier on conversion, so both rows remain archived with null availability. Extra
   zeros are lossless. Reimport affected CSVs into a fresh catalog before replay.
   Existing Parquet files are unchanged.
3. Continue an old stream CSV when its update IDs preserve the timing contract. Start a fresh
   CSV for REST or streams with missing IDs so the explicit availability column can be saved.
   For a mixed archive, keep new captures in a versioned file. The offline research command
   reports the number of unverified or late pairs and the usable observation count in
   `analysis_config.json`.

For this legacy fallback, the local DuckDB and Polars readers accept only ASCII
decimal digits in the nonnegative signed 64-bit range. They check the original
CSV field before numeric inference. Text placeholders, fractions, signs and
overflow cannot establish a receipt. A valid explicit pair time still works
when the optional ID is invalid. In that case the derived ID is null and the
raw CSV retains the original field. Repeated IDs can occur when sampling the
same book. A well-formed ID alone cannot prove an uninterrupted connection.

Appending to a file without an availability column would discard the explicit
pair time. The writer rejects the entire batch before appending if any ID is
not an integer in that range or the two clocks differ. Use a fresh file with
explicit availability instead. Existing files are unchanged. Rebuild suspect
catalogs and research outputs from original CSV bytes in a new directory.

### Resuming CSV capture

The [CSV writer](../../src/bstocks_alpha/dataset.py) locks the local capture while
checking the header and appending a batch. Two cooperating collectors starting at
once share one header. A new file uses CRLF. Existing captures keep their LF or
CRLF terminator. Keep one collector per file for unambiguous provenance. The
lock does not deduplicate samples or join the update sequences of different runs.
Use a regular local file. A writer that cannot acquire the lock within one second
fails so a stuck writer cannot indefinitely block collection.

The collector rejects text fields with embedded CR or LF or over the CSV reader
size limit before writing a batch. An unterminated final row, invalid quoting,
the wrong column count, a repeated final header, or a final line ending that
differs from the header stops the append. Preserve the file and restart in a
fresh path. Close all writers before rotating the file or importing it.

The [append checks](../../tests/test_dataset.py) cover the header and tail only.
They cannot validate every value or earlier row, detect a missing complete sample
or guarantee survival of a power loss. A failed write can leave partial output.

## Source registry

`AnalyticalCatalog` stores:

- source identity and provider;
- dataset/source type;
- expected update cadence;
- arbitrary source metadata;
- optional registered Parquet path.

It also stores canonical instruments.

The registry is metadata only; DuckDB and Parquet remain the storage/query primitives.

### Re-importing a paired bStocks capture

`bstocks-register-data` reads the capture into one temporary DuckDB table, then writes both
Parquet files in a staging directory. The completed files have names such as
`book-<sha256>.parquet` and `reference-<sha256>.parquet`. Their absolute paths and the
instrument registrations become visible together when one DuckDB transaction commits.
Use the paths printed by the command or look them up by source ID.

The paired CSV importer checks the original decimal text of `observed_timestamp_ms`,
`reference_timestamp_ms` and any nonempty `available_timestamp_ms` before conversion.
Like receipt ages, these fields require nonnegative whole milliseconds. A trailing
zero fraction such as `.000` is valid. A nonzero fraction can bring a quote forward
if rounded down, so it aborts the entire import even on the final row. A blank or
absent availability field still uses the legacy rules above. Keep submillisecond
sample precision in `observed_at_utc`. Preserve rejected files for investigation
and do not round them to make the import pass.

For a new import, both source registrations carry the same `capture_sha256` in
their metadata. This is the SHA-256 of the original CSV bytes, including line endings.
It is distinct from each output's `parquet_sha256`. The importer streams the input once
for hashing and checks file identity, size and modification/change timestamps again
after DuckDB materializes the table. A detected change aborts both exports. Use one
closed regular local file in a trusted directory. DuckDB can interpret a literal path
such as `input[1].csv` as `input1.csv`, so paths containing `*`, `?` or `[` are rejected
before import. This check is not a file lock. An undetected swap and restoration or
an untrusted original can still invalidate provenance.

The catalog describes the current import. Keep the original CSV and a separate copy
of the registration metadata for historical audit. Older registrations have no input
digest. Never infer the CSV hash from a Parquet file or a later capture.

Snapshots and health reports read the source registrations for the entire report in one
query. A concurrent re-import becomes visible to the next report. A failed import leaves
the previous catalog registrations unchanged. The output directory retains earlier versions
for audit and can also contain unreferenced files after an interrupted import.

Use a local output directory that supports hard links. Each complete staged file is linked
into that directory without replacing an existing name. If the destination already exists,
the importer checks that it is a regular file and reads it once to verify its SHA-256 against
the staged bytes. A mismatch, symbolic link or publication failure stops registration of
both sources. Preserve conflicting files and retry from the original CSV in a fresh directory.
The [recovery tests](../../tests/test_bstocks_data_plane.py) include readable files from a
different capture with identical timestamps.

New bStocks registrations also store the staged digest in each source's
`parquet_sha256` metadata. For these sources, `query_as_of` streams the entire local file
through SHA-256 before each query, including snapshot and health reads. This adds one
full sequential read per queried source, even for a single timestamp. The catalog checks
file identity, size and modification/change timestamps again before returning rows.
Use absolute local paths without DuckDB glob characters (`*`, `?`, `[`) and regular files.
A missing file, symbolic link, digest mismatch or detected change makes that source
unavailable. The other source remains visible and the existing data quality veto applies.

The CSV importer and queries of hash-verified Parquet files disable DuckDB Hive
partition inference. A directory such as `instrument_id=Y` or `bid=900` must not
change the instrument or price stored in the file. For earlier imports under
such directories, re-import the original CSV into a fresh catalog and directory.
[Regression tests](../../tests/test_bstocks_data_plane.py) cover both paths.

Keep published files immutable. These checks require a trusted catalog and local directory.
They cannot prove source authenticity or detect every concurrent change, such as swapping
a path and restoring it between checks. No automatic repair occurs. Sources without the
metadata, including older content-addressed registrations, keep their previous read
behavior. Re-import the original CSV into a fresh catalog and directory to enable digest
checks. Do not derive a trusted digest from suspect files.

To apply the full-precision availability rule to previously registered captures, re-import
the original CSV in a fresh catalog and directory. This preserves prior Parquet versions
and the historical reports that reference them.

## Quality semantics

`assess_data_quality` produces explicit states:

- `HEALTHY`
- `DEGRADED`
- `STALE`
- `INCOMPLETE`
- `UNAVAILABLE`

Missing observations never become synthetic values. A downstream decision layer should reduce
confidence or block a conclusion when critical sources are stale or unavailable.

If DuckDB reports a Parquet I/O or decoding failure during schema inspection or row retrieval,
the affected source is `UNAVAILABLE`. Its fields are omitted from the snapshot. Healthy sources
remain visible, and the configured data-quality veto still blocks the decision. The journal
records the source and failed operation without copying the filesystem path into the issue.
Restoring a readable file permits a new assessment without revising earlier journal entries.

[Offline regression](../../tests/test_p0_catalog_missing_fields.py) covers a damaged event page
with readable schema, damaged footer metadata and a truncated file. A successful read does not
verify unrequested columns or detect every change to otherwise readable data. Unclassified
engine failures and interruptions still propagate.

### Check a specific instrument

`quantos-data health` reports freshness per registered source. The latest book and the latest
reference can belong to different instruments. To check both for one instrument in an existing
local catalog, name each expected source explicitly:

```bash
quantos-data --catalog data/quantos.duckdb health --instrument SPYBUSDT.BINANCE \
  --source binance.bstocks.book --source binance.bstocks.reference
```

- `--instrument` matches one exact text value in the `instrument_id` column and labels each report
  in `metadata.instrument_id`. A missing column, non-text ID or absent observation gives
  `UNAVAILABLE`. Without `--source`, the check covers only registered sources.
- With either selector, exit 0 requires every requested source to report `HEALTHY`.
  An unregistered source named by `--source` gives `UNAVAILABLE`. A failed check, an empty
  catalog or an unreadable database exits 1. Health opens the catalog read-only. Invalid
  arguments exit 2. Without selectors, read the states in the report even on exit 0.
- Use `--as-of` with a timezone for replay. Freshness follows the registered intervals.
  A source without an expected interval has no age limit. This checks event age only.
  It cannot establish active connections, uninterrupted coverage or a matched capture sequence.

## Multi-source snapshots

`SnapshotBuilder` combines the most recent valid row from each configured source at the same
`as_of` timestamp.

Example conceptual view:

    SPYBUSDT.BINANCE @ 10:00:00 UTC
      binance.book        -> bid / ask @ 09:59:59.800
      binance.reference   -> reference @ 09:59:59.500
      quality             -> health per source

Rows after 10:00:00 UTC are invisible to that snapshot.

This is the foundation for regime, evidence, risk and decision synthesis layers.
