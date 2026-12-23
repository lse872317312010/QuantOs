"""The optional ISO capture clock must agree with the millisecond research key."""

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import polars as pl
import pytest

from bstocks_alpha import research
from bstocks_alpha.data_plane import register_basis_csv
from bstocks_alpha.evidence import BStocksResearchGateEvidenceProvider
from bstocks_alpha.research import analyze_file, prepare_signals
from bstocks_alpha.validation import MATCHED_EXIT_MS
from quantos.data import AnalyticalCatalog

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


@pytest.mark.parametrize(("name", "replacement"), [
    ("available_timestamp_ms", "AVAILABLE_TIMESTAMP_MS"),
    ("observed_at_utc", "Observed_At_Utc"),
    ("available_timestamp_ms", " available_timestamp_ms "),
    ("reference_timestamp_ms", "REFERENCE_TIMESTAMP_MS"),
    ("observed_at_utc", "observed_at_utc,observed_at_utc"),
    ("available_timestamp_ms", "available_timestamp_ms,AVAILABLE_TIMESTAMP_MS"),
    ("symbol", "symbol,symbol"),
])
def test_capture_header_cannot_hide_a_late_or_conflicting_receipt(tmp_path, name, replacement):
    # Both engines can silently rename a repeated field. An unrecognized optional
    # clock can also make the old book_update_id fallback appear sufficient.
    row = capture(START, START.isoformat()) | {
        "base_asset": "X", "inferred_underlying_ticker": "X", "spread_bps": 10.0,
        "reference_price": 100.0, "external_calculation_id": 1,
    }
    conflict = {
        "available_timestamp_ms": row["observed_timestamp_ms"] + 30_000,
        "observed_at_utc": (START + timedelta(seconds=1)).isoformat(),
        "reference_timestamp_ms": row["observed_timestamp_ms"] + 1,
        "symbol": "OTHER",
    }[name]
    parts = replacement.split(",")
    names, cells = list(row), list(row.values())
    index = names.index(name)
    names[index:index + 1] = parts
    cells[index:index + 1] = [row[name], conflict] if len(parts) == 2 else [conflict]
    source = tmp_path / "capture.csv"
    source.write_text(",".join(names) + "\n" + ",".join(map(str, cells)) + "\n")
    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    with pytest.raises(ValueError, match="header"):
        register_basis_csv(catalog, source, output_dir=tmp_path / "pairs")
    assert not list((tmp_path / "pairs").glob("*.parquet"))
    assert not catalog.list_sources()
    with pytest.raises(ValueError, match="header"):
        analyze_file(source, tmp_path / "report", horizons_s=(1,))
    assert not (tmp_path / "report").exists()


@pytest.mark.parametrize("mode", ["exact", "mixed", "blank", "legacy", "rerun"])
def test_research_gate_waits_for_the_last_usable_capture_and_analysis_clock(
    tmp_path, monkeypatch, mode
):
    # Second occurrence of 01:30 in New York. Distinct symbols may share a millisecond.
    last = datetime(2026, 11, 1, 6, 30, 0, 123999, UTC)
    first = last - timedelta(seconds=1)
    clock = last + timedelta(hours=1) if mode == "rerun" else first

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    rows = [
        capture(first, first.isoformat()),
        capture(last, " 2026-11-01T01:30:00.123999000-05:00 "),
    ]
    expected = last
    if mode == "mixed":
        # The last file row or a single row from the largest ms is insufficient.
        other = capture(last, "2026-11-01T12:15:00.123001+05:45")
        blank = other | {"symbol": "ZZZ", "observed_at_utc": ""}
        rows = [other | {"symbol": "AAA"}, *rows, blank]
        later = last + timedelta(seconds=2)
        late = capture(later, later.isoformat())
        late["available_timestamp_ms"] += 1
        rows.append(late)
    if mode in ("legacy", "blank"):
        expected = last.replace(microsecond=123000)
        rows[-1]["observed_at_utc"] = " "
        if mode == "legacy":
            for row in rows:
                del row["observed_at_utc"]

    monkeypatch.setattr(research, "datetime", Clock)
    source, target = tmp_path / "basis.csv", tmp_path / "result"
    pl.DataFrame(rows).write_csv(source)
    analyze_file(source, target, horizons_s=(1,), max_match_lag_ms=0, thresholds_bps=(5.0,))
    # Gate publication uses the exact receipt. The matching key remains in milliseconds.
    labels = pl.read_parquet(target / "forward_outcomes.parquet")
    assert labels["forward_match_lag_ms"].drop_nulls().to_list() == [0]
    path = target / "promotion_gate.csv"
    gate = pl.read_csv(path)
    available = max(clock, expected)
    assert gate["available_at"].unique().to_list() == [available.isoformat()]
    context = gate.select(
        "horizon_s", "market_session", "preferred_side", "threshold_bps"
    ).row(0, named=True)
    reader = BStocksResearchGateEvidenceProvider(path)
    query = {"instrument": "TEST.BINANCE", "context": context}
    assert not reader.collect_evidence(**query, as_of=available - timedelta(microseconds=1))
    local = available.astimezone(ZoneInfo("America/New_York"))
    assert len(reader.collect_evidence(**query, as_of=local)) == 1
