"""Offline P1 pair and statement review through the analyst workspace and journal."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from bstocks_alpha.data_plane import register_basis_csv
from bstocks_alpha.evidence import BStocksBasisEvidenceProvider
from quantos.contracts import DecisionStance, DecisionState
from quantos.data import AnalyticalCatalog, DataQualityState, SnapshotBuilder, fomc
from quantos.decision import DecisionJournal, RuleBasedDecisionSynthesizer
from quantos.evidence import (
    DataQualityEvidenceProvider,
    EvidenceEngine,
    TopOfBookLiquidityEvidenceProvider,
)
from quantos.evidence.fomc import FomcStatementEvidenceProvider
from quantos.risk import DataQualityRiskProvider, LiquidityRiskProvider, RiskEngine
from quantos.workspace import AnalystReviewEngine

INSTRUMENT = "SPYBUSDT.BINANCE"
URI = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm"
CAPTURE = datetime(2026, 11, 30, 6, 46, 8, 774783, UTC)
TICK = timedelta(microseconds=1)
REVIEW = CAPTURE + TICK
BASIS = "binance-bstocks-basis"


@pytest.fixture
def market(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import verify_p1_pair
    import verify_p1_stream

    capture = tmp_path / "synthetic.csv"
    capture.write_text(
        "observed_timestamp_ms,symbol,base_asset,inferred_underlying_ticker,bid,ask,mid,"
        "spread_bps,reference_price,reference_timestamp_ms,reference_lag_ms,"
        "external_calculation_id,book_age_ms,reference_receive_age_ms,book_update_id,"
        "observed_at_utc,available_timestamp_ms\n"
        # One REST pair, followed a minute later by two stream samples.
        "1796021168774,SPYBUSDT,SPYB,SPY,99,99.01,99.005,1.01,100,1796021167474,1300,"
        "1,150,0,,2026-11-30T14:46:08.774783+08:00,1796021168774\n"
        "1796021228774,SPYBUSDT,SPYB,SPY,100,100.01,100.005,1,100,1796021227474,1300,"
        "1,150,0,42,2026-11-30T06:47:08.774783Z,1796021228774\n"
        "1796021228775,SPYBUSDT,SPYB,SPY,98,98.01,98.005,1.02,98,1796021227473,1302,"
        "1,150,0,43,2026-11-30T06:47:08.775783Z,1796021228775\n",
        encoding="ascii",
    )
    catalog = AnalyticalCatalog(tmp_path / "market.duckdb")
    paths = register_basis_csv(catalog, capture, output_dir=tmp_path / "parquet")
    builder = SnapshotBuilder(catalog)

    def snapshot(at=REVIEW, *, stream=False):
        queries = verify_p1_stream.QUERIES if stream else verify_p1_pair.QUERIES
        return builder.build(INSTRUMENT, as_of=at, sources=queries)

    return snapshot, paths


@pytest.fixture
def archive(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return REVIEW.astimezone(tz)

    monkeypatch.setattr(fomc, "datetime", Clock)
    archive = fomc.FomcArchive(AnalyticalCatalog(tmp_path / "statement.duckdb"))
    archive.record(
        URI,
        b"<p>Synthetic statement.</p>",
        published_at=CAPTURE - timedelta(days=2),
        first_seen_at=CAPTURE - timedelta(hours=1),
    )
    return archive


@pytest.fixture
def review_engine(tmp_path, archive):
    providers = (
        DataQualityEvidenceProvider(),
        TopOfBookLiquidityEvidenceProvider(bid_field="book.bid", ask_field="book.ask"),
        BStocksBasisEvidenceProvider(require_paired_capture=True),
        FomcStatementEvidenceProvider(archive, URI, 1),
    )
    journal = DecisionJournal(tmp_path / "review.jsonl")
    return AnalystReviewEngine(
        evidence_engine=EvidenceEngine(
            providers, required_providers=tuple(p.name for p in providers)
        ),
        risk_engine=RiskEngine((DataQualityRiskProvider(), LiquidityRiskProvider())),
        synthesizer=RuleBasedDecisionSynthesizer(),
        journal=journal,
    )


@pytest.fixture
def review(review_engine):
    def run(snap, *, at=None, blocked_by=None):
        session = review_engine.review(
            instruments=(INSTRUMENT,),
            as_of=at or snap.as_of,
            context_by_instrument={INSTRUMENT: {"snapshot": snap}},
        )
        (candidate,) = session.snapshot.candidates
        (saved,) = review_engine.journal.entries()[-1]["candidates"]
        assert saved["state"] == candidate.state.value
        assert saved["risk"]["blockers"] == list(candidate.risk.blockers)
        if blocked_by:
            assert any(f.provider == blocked_by for f in session.failures)
            assert f"required evidence unavailable: {blocked_by}" in candidate.risk.blockers
            assert candidate.state is DecisionState.BLOCKED
            assert candidate.stance is DecisionStance.AVOID
            assert saved["priority_score"] == candidate.priority_score == 0
            assert all(e.source != blocked_by for e in candidate.evidence)
        else:
            assert not session.failures
            assert not candidate.risk.blockers
        return candidate

    return run


def test_pair_and_required_statement_have_distinct_visibility_boundaries(market, archive, review):
    snapshot, _ = market
    review(snapshot(CAPTURE - TICK), blocked_by=BASIS)
    early = review(snapshot(CAPTURE), blocked_by=fomc.SOURCE_FAMILY)
    assert any(e.source == BASIS for e in early.evidence)
    at = REVIEW.astimezone(timezone(timedelta(hours=8)))
    current = review(snapshot(), at=at)
    assert current.state is DecisionState.CANDIDATE
    assert current.priority_score > 0
    with archive.catalog.connection() as con:
        con.execute("UPDATE quantos_fomc_statements SET raw_body = 'damaged'")
    review(snapshot(), blocked_by=fomc.SOURCE_FAMILY)


def test_stale_pair_degrades_but_cached_snapshot_or_report_blocks(market, review):
    snapshot, _ = market
    late = REVIEW + timedelta(seconds=30)
    old, rebuilt = snapshot(), snapshot(late)
    assert all(q.state is DataQualityState.STALE for q in rebuilt.quality)
    stale = review(rebuilt)
    assert stale.state is DecisionState.INVESTIGATE
    assert stale.risk.warnings and stale.risk.overall_score == pytest.approx(0.8)
    review(old, at=late, blocked_by=BASIS)
    review(replace(rebuilt, quality=(rebuilt.quality[0], old.quality[1])), blocked_by=BASIS)


def test_latest_events_from_two_rows_cannot_invent_a_directional_edge(market, review):
    snapshot, _ = market
    at = CAPTURE + timedelta(minutes=1)
    assert review(snapshot(at, stream=True)).stance is DecisionStance.NEUTRAL
    # Both samples were flat. A regressing reference clock selects row 2 against book 3.
    mixed = snapshot(at + timedelta(milliseconds=1), stream=True)
    assert all(q.state is DataQualityState.HEALTHY for q in mixed.quality)
    data = mixed.values
    assert (data["book.capture_sequence"], data["ref.capture_sequence"]) == (3, 2)
    assert (data["book.ask"], data["ref.reference_price"]) == (98.01, 100)
    review(mixed, blocked_by=BASIS)


@pytest.mark.parametrize("side", [0, 1], ids=["book", "reference"])
def test_missing_market_side_blocks_but_preserves_statement(market, review, side):
    snapshot, paths = market
    paths[side].unlink()
    partial = snapshot()
    assert partial.quality[side].state is DataQualityState.UNAVAILABLE
    candidate = review(partial, blocked_by=BASIS)
    assert any(e.source == fomc.SOURCE_FAMILY for e in candidate.evidence)
