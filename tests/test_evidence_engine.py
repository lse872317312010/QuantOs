from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from quantos.contracts import EvidenceDomain
from quantos.data import (
    DataQualityReport,
    DataQualityState,
    MarketSnapshot,
)
from quantos.evidence import (
    DataQualityEvidenceProvider,
    EvidenceEngine,
    ScalarRegimeEvidenceProvider,
    TopOfBookLiquidityEvidenceProvider,
    ZScoreAnomalyEvidenceProvider,
)
from quantos.risk import LiquidityRiskProvider

NOW = datetime(2026, 10, 4, tzinfo=UTC)


def snapshot() -> MarketSnapshot:
    return MarketSnapshot(
        instrument_id="SPYBUSDT.BINANCE",
        as_of=NOW,
        values={"book_bid": 100.0, "book_ask": 100.2},
        source_ids=("book",),
        quality=(
            DataQualityReport(
                source_id="book",
                as_of=NOW,
                state=DataQualityState.HEALTHY,
                freshness_s=0.1,
                completeness=1.0,
                last_event_at=NOW,
            ),
        ),
    )


def test_evidence_engine_collects_multiple_domains() -> None:
    batch = EvidenceEngine(
        (
            DataQualityEvidenceProvider(),
            TopOfBookLiquidityEvidenceProvider(),
        )
    ).collect(
        instrument="SPYBUSDT.BINANCE",
        as_of=NOW,
        context={"snapshot": snapshot()},
    )

    assert {item.domain for item in batch.evidence} == {
        EvidenceDomain.DATA_QUALITY,
        EvidenceDomain.LIQUIDITY,
    }
    assert batch.failures == ()


def test_evidence_engine_isolates_provider_failure() -> None:
    class BrokenProvider:
        @property
        def name(self) -> str:
            return "broken"

        def collect_evidence(self, **_: object) -> tuple[()]:
            raise RuntimeError("provider failed")

    batch = EvidenceEngine((BrokenProvider(),)).collect(
        instrument="SPYBUSDT.BINANCE",
        as_of=NOW,
        context={"snapshot": snapshot()},
    )

    assert batch.evidence == ()
    assert batch.failures[0].provider == "broken"


def test_required_empty_evidence_and_future_market_snapshot_are_visible():
    provider = TopOfBookLiquidityEvidenceProvider()
    with pytest.raises(ValueError, match="unknown required"):
        EvidenceEngine((provider,), required_providers=("misspelled",))
    engine = EvidenceEngine((provider,), required_providers=(provider.name,))
    for snap in (replace(snapshot(), values={}), replace(snapshot(), as_of=NOW + timedelta(seconds=1))):
        batch = engine.collect(instrument=snap.instrument_id, as_of=NOW, context={"snapshot": snap})
        assert batch.evidence == ()
        assert batch.failures[0].required

    wrong = engine.collect(instrument="OTHER", as_of=NOW, context={"snapshot": snapshot()})
    assert "different instrument" in wrong.failures[0].error


def test_anomaly_and_regime_providers_add_independent_domains() -> None:
    snap = snapshot()
    snap = MarketSnapshot(
        instrument_id=snap.instrument_id,
        as_of=snap.as_of,
        values={**snap.values, "basis_bps": 30.0},
        source_ids=snap.source_ids,
        quality=snap.quality,
    )
    batch = EvidenceEngine(
        (
            ZScoreAnomalyEvidenceProvider("basis_bps", min_abs_z=2.0),
            ScalarRegimeEvidenceProvider(
                "realized_vol_bps",
                low_threshold=10.0,
                high_threshold=30.0,
            ),
        )
    ).collect(
        instrument=snap.instrument_id,
        as_of=NOW,
        context={
            "snapshot": snap,
            "baselines": {"basis_bps": {"mean": 0.0, "std": 10.0}},
            "metrics": {"realized_vol_bps": 40.0},
        },
    )

    assert {item.domain for item in batch.evidence} == {
        EvidenceDomain.ANOMALY,
        EvidenceDomain.REGIME,
    }
    regimes = [item for item in batch.evidence if item.domain is EvidenceDomain.REGIME]
    assert regimes[0].metadata["regime"] == "HIGH"


def numeric_batch(required=(), *, min_abs_z=2.0, **overrides):
    values = {
        "book_bid": 100.0, "book_ask": 100.2, "basis": 3.0,
        "mean": 0.0, "std": 1.0, "vol": 20.0, **overrides,
    }
    snap = replace(snapshot(), values=values)
    return EvidenceEngine(
        (
            TopOfBookLiquidityEvidenceProvider(source="book"),
            ZScoreAnomalyEvidenceProvider("basis", min_abs_z=min_abs_z, source="anomaly"),
            ScalarRegimeEvidenceProvider(
                "vol", low_threshold=10, high_threshold=30, source="regime"
            ),
        ),
        required_providers=required,
    ).collect(
        instrument=snap.instrument_id,
        as_of=NOW,
        context={
            "snapshot": snap,
            "baselines": {"basis": {"mean": values["mean"], "std": values["std"]}},
            "metrics": {"vol": values["vol"]},
        },
    )


@pytest.mark.parametrize("required", [False, True])
@pytest.mark.parametrize(("provider", "overrides"), [
    ("book", {"book_bid": float("nan")}),
    ("book", {"book_ask": Decimal("1e500")}),
    ("book", {"book_bid": True}),
    ("book", {"book_bid": 1e308, "book_ask": 1.5e308}),
    ("anomaly", {"basis": Decimal("NaN")}),
    ("anomaly", {"mean": float("-inf")}),
    ("anomaly", {"std": float("inf")}),
    ("anomaly", {"std": False}),
    ("anomaly", {"basis": 1e308, "mean": -1e308, "std": 1e308}),
    ("anomaly", {"std": 5e-324}),
    ("regime", {"vol": float("nan")}),
    ("regime", {"vol": True}),
    ("regime", {"vol": Decimal("Infinity")}),
    ("regime", {"vol": "private malformed text"}),
])
def test_unusable_measurement_is_an_isolated_provider_failure(provider, overrides, required):
    batch = numeric_batch((provider,) if required else (), **overrides)
    assert {item.source for item in batch.evidence} == {"book", "anomaly", "regime"} - {provider}
    failure, = batch.failures
    assert (failure.provider, failure.required) == (provider, required)
    assert "finite" in failure.error
    assert "private malformed text" not in failure.error
    if provider == "book":
        risk = LiquidityRiskProvider().assess(
            instrument=batch.instrument, as_of=NOW, evidence=batch.evidence, context={}
        )
        assert risk.blockers == ("liquidity evidence unavailable",)


@pytest.mark.parametrize(
    "bad", [True, float("nan"), float("inf"), Decimal("NaN"), 10**400],
    ids=["flag", "nan", "infinity", "decimal-nan", "out-of-range"],
)
def test_unusable_numeric_settings_are_rejected_before_collection(bad):
    with pytest.raises(ValueError):
        ZScoreAnomalyEvidenceProvider("basis", min_abs_z=bad)
    with pytest.raises(ValueError):
        ScalarRegimeEvidenceProvider("vol", low_threshold=bad, high_threshold=2.0)
    with pytest.raises(ValueError):
        ScalarRegimeEvidenceProvider("vol", low_threshold=0.0, high_threshold=bad)


@pytest.mark.parametrize("std", [None, 0, -1])
def test_missing_quotes_and_absent_or_nonpositive_scale_still_yield_no_claim(std):
    batch = numeric_batch(book_bid=None, std=std)
    assert [item.source for item in batch.evidence] == ["regime"]
    assert not batch.failures


def test_finite_decimal_inputs_keep_prices_thresholds_and_confidence():
    batch = numeric_batch(book_bid=Decimal(100), book_ask="100.2", basis=Decimal(2), vol=30)
    assert not batch.failures
    claims = {item.source: item for item in batch.evidence}
    assert claims["book"].metadata["spread_bps"] == pytest.approx(0.2 / 100.1 * 10_000)
    assert claims["anomaly"].metadata["zscore"] == 2.0
    assert claims["anomaly"].confidence == 0.5
    assert claims["regime"].metadata["regime"] == "NORMAL"
    assert all(item.directional_score == 0.0 for item in batch.evidence)


@pytest.mark.parametrize(("value", "threshold", "confidence"), [
    (1e308, 1e308, 0.5),
    (-1.5e308, 1e308, 0.75),
    (1e308, 5e-324, 1.0),
    (-3, Decimal(2), 0.75),
])
def test_finite_anomaly_confidence_scales_without_overflow(value, threshold, confidence):
    batch = numeric_batch(basis=value, min_abs_z=threshold)
    assert not batch.failures
    anomaly, = [item for item in batch.evidence if item.domain is EvidenceDomain.ANOMALY]
    assert anomaly.confidence == confidence


def test_numpy_boolean_is_not_a_price_but_numeric_scalars_still_work():
    np = pytest.importorskip("numpy")
    batch = numeric_batch(book_bid=np.bool_(True), basis=np.float32(3), vol=np.int64(15))
    assert {item.source for item in batch.evidence} == {"anomaly", "regime"}
    assert [failure.provider for failure in batch.failures] == ["book"]


def test_conversion_error_from_a_numeric_subclass_does_not_disclose_its_payload():
    class BadPrice(float):
        def __float__(self):
            raise RuntimeError("private synthetic quote")

    failure, = numeric_batch(book_bid=BadPrice(10)).failures
    assert failure.error == "bid must be a finite number"
