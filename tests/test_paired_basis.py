"""The paired-capture mode must never fall back to the legacy flat fields."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from bstocks_alpha.data_plane import BOOK_SOURCE_ID, REFERENCE_SOURCE_ID
from bstocks_alpha.evidence import BStocksBasisEvidenceProvider
from quantos.data import DataQualityReport, DataQualityState, MarketSnapshot
from quantos.evidence import EvidenceEngine

# The second 01:30 in New York, after the fall-back.
AT = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
LOCAL = AT.astimezone(ZoneInfo("America/New_York"))
SOURCES = (BOOK_SOURCE_ID, REFERENCE_SOURCE_ID)


def pair():
    return MarketSnapshot(
        instrument_id="SPYBUSDT.BINANCE", as_of=AT, source_ids=SOURCES,
        values={
            "book.bid": 99, "book.ask": 100, "ref.reference_price": 101,
            "book.capture_sequence": 3, "ref.capture_sequence": 3,
            "book.ts_available": AT, "ref.ts_available": LOCAL,
            "book_bid": 107, "book_ask": 108, "reference_price": 103,
        },
        quality=tuple(
            DataQualityReport(source, AT, DataQualityState.HEALTHY, 0.0, 1.0, AT)
            for source in SOURCES
        ),
    )


def collect(snapshot, *, paired=True):
    provider = BStocksBasisEvidenceProvider(require_paired_capture=paired)
    return EvidenceEngine((provider,), required_providers=(provider.name,)).collect(
        instrument=snapshot.instrument_id, as_of=LOCAL, context={"snapshot": snapshot},
    )


def test_pair_has_traceable_capture_and_uses_only_prefixed_fields():
    snap = pair()
    (row,) = collect(snap).evidence
    assert row.metadata["preferred_side"] == "LONG"
    assert row.metadata["capture_sequence"] == 3
    assert row.metadata["capture_available_at"] == AT.isoformat()
    (legacy,) = collect(snap, paired=False).evidence
    assert legacy.metadata["preferred_side"] == "SHORT"
    assert "capture_sequence" not in legacy.metadata


@pytest.mark.parametrize("fields", [
    {"book.capture_sequence": True, "ref.capture_sequence": 1},
    {"book.capture_sequence": 0, "ref.capture_sequence": 0},
    {"ref.capture_sequence": 3.0},
    {"ref.capture_sequence": 4},
    {"book.ts_available": LOCAL.replace(fold=0)},
    {"ref.ts_available": LOCAL.replace(tzinfo=None)},
    {"ref.ts_available": None},
    {"book.ts_available": AT + timedelta(microseconds=1),
     "ref.ts_available": AT + timedelta(microseconds=1)},
    {"ref.reference_price": None},
])
def test_malformed_partial_or_mixed_pairs_fail_as_required_evidence(fields):
    snap = pair()
    batch = collect(replace(snap, values=snap.values | fields))
    assert not batch.evidence
    (failure,) = batch.failures
    assert failure.required


def test_pair_requires_both_source_identifiers_and_both_current_quality_reports():
    snap = pair()
    book, ref = snap.quality
    for bad in (
        replace(snap, source_ids=(BOOK_SOURCE_ID, BOOK_SOURCE_ID)),
        replace(snap, quality=(book,)),
        replace(snap, quality=(book, book)),
        replace(snap, quality=(book, replace(ref, state=DataQualityState.UNAVAILABLE))),
        replace(snap, quality=(book, replace(ref, last_event_at=None))),
        replace(snap, quality=(book, replace(ref, freshness_s=1.0))),
    ):
        batch = collect(bad)
        assert not batch.evidence and batch.failures[0].required
