from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from quantos.data import (
    DataQualityReport,
    DataQualityState,
    DataSource,
    Instrument,
    MarketEvent,
    MarketEventType,
    assess_data_quality,
)

NOW = datetime(2026, 10, 4, 0, 0, tzinfo=UTC)


def test_market_event_requires_aware_monotonic_timestamps() -> None:
    event = MarketEvent(
        source_id="binance.book",
        instrument_id="SPYBUSDT.BINANCE",
        event_type=MarketEventType.QUOTE,
        ts_event=NOW,
        ts_received=NOW + timedelta(milliseconds=10),
        payload={"bid": 100.0, "ask": 100.1},
    )
    assert event.event_type is MarketEventType.QUOTE

    with pytest.raises(ValueError, match="timezone-aware"):
        MarketEvent(
            source_id="binance.book",
            instrument_id="SPYBUSDT.BINANCE",
            event_type=MarketEventType.QUOTE,
            ts_event=NOW.replace(tzinfo=None),
            ts_received=NOW,
        )


def test_quality_marks_stale_and_incomplete_without_inventing_observations() -> None:
    source = DataSource(
        source_id="binance.book",
        provider="binance",
        dataset="bookTicker",
        source_type="websocket",
        expected_interval_s=1.0,
    )

    stale = assess_data_quality(
        source,
        as_of=NOW,
        last_event_at=NOW - timedelta(seconds=4),
        observed_count=10,
        expected_count=10,
    )
    assert stale.state is DataQualityState.STALE

    incomplete = assess_data_quality(
        source,
        as_of=NOW,
        last_event_at=NOW - timedelta(milliseconds=100),
        observed_count=8,
        expected_count=10,
    )
    assert incomplete.state is DataQualityState.INCOMPLETE
    assert incomplete.completeness == pytest.approx(0.8)


def test_quote_age_uses_elapsed_seconds_in_repeated_hour() -> None:
    ny = ZoneInfo("America/New_York")
    first = datetime(2026, 11, 1, 1, 45, tzinfo=ny, fold=0)
    later = datetime(2026, 11, 1, 1, 15, tzinfo=ny, fold=1)
    source = DataSource("s", "p", "quotes", "parquet", expected_interval_s=1)
    report = assess_data_quality(source, as_of=later, last_event_at=first, observed_count=1)
    assert report.freshness_s == 1800
    assert report.state is DataQualityState.STALE
    future = assess_data_quality(source, as_of=first, last_event_at=later, observed_count=1)
    assert future.state is DataQualityState.UNAVAILABLE
    assert future.last_event_at is None
    assert future.freshness_s is None
    assert future.completeness is None
    assert "after as_of" in future.issues[0]


def test_instrument_identity_keeps_raw_symbol_separate() -> None:
    instrument = Instrument(
        instrument_id="SPYBUSDT.BINANCE",
        symbol="SPYBUSDT",
        raw_symbol="SPYBUSDT",
        venue="BINANCE",
        asset_class="TOKENIZED_EQUITY",
        quote_currency="USDT",
    )
    assert instrument.instrument_id.endswith(".BINANCE")


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), True])
def test_unusable_cadence_cannot_disable_stale_detection(bad):
    with pytest.raises(ValueError, match="expected_interval_s"):
        DataSource("demo", "fixture", "book", "test", expected_interval_s=bad)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), True])
def test_unusable_multiplier_cannot_turn_old_data_healthy(bad):
    source = DataSource("demo", "fixture", "book", "test", expected_interval_s=1)
    with pytest.raises(ValueError, match="stale_after_intervals"):
        assess_data_quality(
            source, as_of=NOW, last_event_at=NOW - timedelta(days=1),
            observed_count=1, stale_after_intervals=bad,
        )


def test_finite_inputs_must_produce_a_finite_staleness_limit():
    source = DataSource("demo", "fixture", "book", "test", expected_interval_s=1e308)
    with pytest.raises(ValueError, match="stale limit"):
        assess_data_quality(source, as_of=NOW, last_event_at=NOW, observed_count=1)


@pytest.mark.parametrize("field", ["observed_count", "expected_count"])
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 1.5, True])
def test_invalid_counts_do_not_produce_completeness(field, bad):
    source = DataSource("demo", "fixture", "book", "test")
    counts = {"observed_count": 1, "expected_count": 2, field: bad}
    with pytest.raises(ValueError, match=field):
        assess_data_quality(source, as_of=NOW, last_event_at=NOW, **counts)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), True])
def test_non_numeric_or_unbounded_freshness_is_never_a_valid_report(bad):
    with pytest.raises(ValueError, match="freshness_s"):
        DataQualityReport("demo", NOW, DataQualityState.HEALTHY, bad, 1.0)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), False])
def test_invalid_completeness_cannot_enter_a_quality_report(bad):
    with pytest.raises(ValueError, match="completeness"):
        DataQualityReport("demo", NOW, DataQualityState.HEALTHY, 0.0, bad)


def test_positive_intervals_cannot_underflow_to_zero():
    source = DataSource("demo", "fixture", "book", "test", expected_interval_s=1e-300)
    with pytest.raises(ValueError, match="stale limit"):
        assess_data_quality(
            source, as_of=NOW, last_event_at=NOW, observed_count=1, stale_after_intervals=1e-100,
        )


def test_valid_boundary_and_zero_expected_count_keep_their_meaning():
    source = DataSource("demo", "fixture", "book", "test", expected_interval_s=0.5)
    report = assess_data_quality(
        source, as_of=NOW, last_event_at=NOW - timedelta(seconds=1.5),
        observed_count=1, expected_count=0,
    )
    assert report.state is DataQualityState.HEALTHY
    assert report.completeness == 1.0
    assert report.freshness_s == 1.5
