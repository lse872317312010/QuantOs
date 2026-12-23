"""The optional ISO capture clock must agree with the millisecond research key."""

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import polars as pl
import pytest

from bstocks_alpha.research import analyze_file, prepare_signals
from bstocks_alpha.validation import MATCHED_EXIT_MS

START = datetime(2026, 7, 2, 14, tzinfo=UTC)


def capture(at, text):
    ms = int(at.timestamp()) * 1000 + at.microsecond // 1000
    return {
        "symbol": "TEST",
        "observed_timestamp_ms": ms,
        "observed_at_utc": text,
        "available_timestamp_ms": ms,
        "book_update_id": 7,
        "book_age_ms": 0,
        "reference_receive_age_ms": 0,
        "reference_timestamp_ms": ms,
        "reference_lag_ms": 0,
        "bid": 100.0,
        "ask": 101.0,
        "mid": 100.5,
        "basis_bps": -5.0,
        "long_convergence_bps": 8.0,
        "short_convergence_bps": -2.0,
        "gross_convergence_edge_bps": 8.0,
    }


def test_conflicting_iso_capture_cannot_be_a_signal_or_matched_exit(tmp_path):
    source, output = tmp_path / "capture.csv", tmp_path / "analysis"
    rows = [
        capture(START + timedelta(milliseconds=ms), text)
        for ms, text in [
            (0, "2026-07-02T14:00:00Z"),
            (1000, "2026-07-02T14:00:01.001Z"),  # actual capture after claimed exit
            (1020, "2026-07-02T14:00:01.019999Z"),
            (1040, "2026-07-02T14:00:01.04000000001Z"),
            (1060, "2026-07-02T14:00:01.060"),
            (1080, "bad"),
            (1100, "2026-07-02T19:45:01.100999000000+05:45"),
        ]
    ]
    rows[1]["available_timestamp_ms"] = None  # legacy update ID cannot repair the ISO clock
    pl.DataFrame(rows).write_csv(source)
    analyze_file(source, output, horizons_s=(1,), max_match_lag_ms=100)

    first, last = rows[0], rows[-1]
    signals = pl.read_parquet(output / "signals.parquet")
    assert signals["observed_at_utc"].to_list() == [
        first["observed_at_utc"],
        last["observed_at_utc"],
    ]
    outcomes = pl.read_parquet(output / "forward_outcomes.parquet")
    assert outcomes[MATCHED_EXIT_MS].to_list() == [last["observed_timestamp_ms"], None]
    assert outcomes["forward_match_lag_ms"].to_list() == [100, None]
    config = json.loads((output / "analysis_config.json").read_text())
    assert config["unverified_or_late_observations"] == 5
    assert config["usable_observations"] == 2


def test_offset_instants_cross_midnight_spring_gap_and_both_repeated_hours():
    eastern = ZoneInfo("America/New_York")
    valid = []
    for at in (
        datetime(2026, 3, 8, 6, 59, 59, 999999, UTC),
        datetime(2026, 3, 8, 7, tzinfo=UTC),
        datetime(2026, 7, 2, 0, tzinfo=UTC),
        datetime(2026, 11, 1, 5, 30, 0, 123456, UTC),
        datetime(2026, 11, 1, 6, 30, 0, 123456, UTC),
    ):
        valid.append(capture(at, at.astimezone(eastern).isoformat()))
    early, late = valid[-2:]
    swapped = [
        early | {"observed_at_utc": late["observed_at_utc"]},
        late | {"observed_at_utc": early["observed_at_utc"]},
    ]
    signals = prepare_signals(pl.DataFrame([*valid, *swapped]))
    assert signals["observed_timestamp_ms"].to_list() == [r["observed_timestamp_ms"] for r in valid]


def test_missing_iso_capture_preserves_only_otherwise_verified_legacy_samples():
    rows = []
    for index, text in enumerate((None, "", "  ")):
        row = capture(START + timedelta(seconds=index), text)
        del row["available_timestamp_ms"]
        rows.append(row)
    missing_id = rows[0] | {"book_update_id": None}
    frame = pl.DataFrame([*rows, missing_id])
    for data in (frame, frame.drop("observed_at_utc")):
        signals = prepare_signals(data)
        assert signals["observed_timestamp_ms"].to_list() == [
            r["observed_timestamp_ms"] for r in rows
        ]


def test_unrepresentable_or_malformed_iso_cannot_be_reinterpreted_as_missing(tmp_path):
    path, target = tmp_path / "invalid.csv", tmp_path / "result"
    pl.DataFrame(
        [
            capture(START, "2026-07-02T13:59:60Z"),
            capture(START, "2026-07-02T14:00:00.0000001Z"),
            capture(START, "2026-07-02T14:00:00+0000"),
            capture(START, "2026-07-02T14:00:00UTC"),
            capture(START, "2026-02-30T14:00:00Z"),
        ]
    ).write_csv(path)
    with pytest.raises(ValueError, match="No usable observations"):
        analyze_file(path, target)
    assert not target.exists()
