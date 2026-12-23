"""Generic evidence providers for data quality and liquidity."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from numbers import Real
from typing import Any

from quantos.contracts import Evidence, EvidenceDomain
from quantos.data import DataQualityState, MarketSnapshot


def _as_float(value: Any, label: str = "value") -> float:
    """Keep the raw value out of the engine's failure report."""
    error = f"{label} must be a finite number"
    # Some scalar flags, including NumPy booleans, convert to 0.0 or 1.0.
    if isinstance(value, (Real, Decimal, str, bytes, bytearray)) and not isinstance(value, bool):
        try:
            number = float(value)
        except Exception:  # noqa: BLE001 - custom numeric conversions can echo the input
            raise ValueError(error) from None
        if math.isfinite(number):
            return number
    raise ValueError(error)


def _snapshot(context: dict[str, Any], instrument: str, as_of: datetime) -> MarketSnapshot:
    value = context.get("snapshot")
    if not isinstance(value, MarketSnapshot):
        raise TypeError("context['snapshot'] must be a MarketSnapshot")
    value.require_for_review(instrument, as_of)
    return value


class DataQualityEvidenceProvider:
    @property
    def name(self) -> str:
        return "data-quality"

    def collect_evidence(
        self,
        *,
        instrument: str,
        as_of: datetime,
        context: dict[str, Any],
    ) -> Sequence[Evidence]:
        snapshot = _snapshot(context, instrument, as_of)
        evidence: list[Evidence] = []

        for report in snapshot.quality:
            confidence = {
                DataQualityState.HEALTHY: 1.0,
                DataQualityState.DEGRADED: 0.7,
                DataQualityState.INCOMPLETE: 0.5,
                DataQualityState.STALE: 0.2,
                DataQualityState.UNAVAILABLE: 0.0,
            }[report.state]
            evidence.append(
                Evidence(
                    domain=EvidenceDomain.DATA_QUALITY,
                    source=report.source_id,
                    summary=f"{report.source_id} data quality is {report.state.value}",
                    observed_at=report.as_of,
                    confidence=confidence,
                    directional_score=0.0,
                    metadata={
                        "instrument": instrument,
                        "freshness_s": report.freshness_s,
                        "completeness": report.completeness,
                        "issues": report.issues,
                    },
                )
            )
        return evidence


class TopOfBookLiquidityEvidenceProvider:
    """Explain top-of-book spread from a generic snapshot."""

    def __init__(
        self,
        *,
        bid_field: str = "book_bid",
        ask_field: str = "book_ask",
        source: str = "top-of-book-liquidity",
    ) -> None:
        self.bid_field = bid_field
        self.ask_field = ask_field
        self._source = source

    @property
    def name(self) -> str:
        return self._source

    def collect_evidence(
        self,
        *,
        instrument: str,
        as_of: datetime,
        context: dict[str, Any],
    ) -> Sequence[Evidence]:
        snapshot = _snapshot(context, instrument, as_of)
        bid_raw = snapshot.values.get(self.bid_field)
        ask_raw = snapshot.values.get(self.ask_field)
        if bid_raw is None or ask_raw is None:
            return ()

        bid = _as_float(bid_raw, "bid")
        ask = _as_float(ask_raw, "ask")
        if bid <= 0 or ask < bid:
            raise ValueError("invalid top-of-book values")

        mid = _as_float((bid + ask) / 2.0, "midpoint")
        spread_bps = _as_float((ask - bid) / mid * 10_000.0, "spread")
        quality_confidences = [
            {
                DataQualityState.HEALTHY: 1.0,
                DataQualityState.DEGRADED: 0.7,
                DataQualityState.INCOMPLETE: 0.5,
                DataQualityState.STALE: 0.2,
                DataQualityState.UNAVAILABLE: 0.0,
            }[report.state]
            for report in snapshot.quality
        ]
        confidence = min(quality_confidences) if quality_confidences else 0.5

        return (
            Evidence(
                domain=EvidenceDomain.LIQUIDITY,
                source=self._source,
                summary=f"top-of-book spread {spread_bps:.2f} bps",
                observed_at=snapshot.as_of,
                confidence=confidence,
                directional_score=0.0,
                metadata={
                    "instrument": instrument,
                    "bid": bid,
                    "ask": ask,
                    "mid": mid,
                    "spread_bps": spread_bps,
                },
            ),
        )


class ZScoreAnomalyEvidenceProvider:
    """Flag scalar snapshot fields whose current value is far from a supplied baseline."""

    def __init__(
        self,
        field: str,
        *,
        min_abs_z: float = 2.0,
        source: str | None = None,
    ) -> None:
        min_abs_z = _as_float(min_abs_z, "min_abs_z")
        if min_abs_z <= 0:
            raise ValueError("min_abs_z must be positive")
        self.field = field
        self.min_abs_z = min_abs_z
        self._source = source or f"zscore-anomaly:{field}"

    @property
    def name(self) -> str:
        return self._source

    def collect_evidence(
        self,
        *,
        instrument: str,
        as_of: datetime,
        context: dict[str, Any],
    ) -> Sequence[Evidence]:
        snapshot = _snapshot(context, instrument, as_of)
        raw = snapshot.values.get(self.field)
        if raw is None:
            return ()

        baseline = context.get("baselines", {}).get(self.field)
        if not isinstance(baseline, dict):
            return ()
        mean = baseline.get("mean")
        std = baseline.get("std")
        if mean is None or std is None:
            return ()
        std = _as_float(std, "baseline standard deviation")
        if std <= 0:
            return ()

        value = _as_float(raw, "observation")
        mean = _as_float(mean, "baseline mean")
        zscore = _as_float((value - mean) / std, "z-score")
        magnitude = abs(zscore)
        if magnitude < self.min_abs_z:
            return ()

        # Cap |z| / (2 * threshold) before doubling a large threshold or dividing by a tiny one.
        confidence = 1.0
        if magnitude - self.min_abs_z < self.min_abs_z:
            confidence = (magnitude / self.min_abs_z) / 2.0
        return (
            Evidence(
                domain=EvidenceDomain.ANOMALY,
                source=self._source,
                summary=f"{self.field} anomaly z={zscore:.2f}",
                observed_at=as_of,
                confidence=confidence,
                directional_score=0.0,
                metadata={
                    "instrument": instrument,
                    "field": self.field,
                    "value": value,
                    "baseline_mean": mean,
                    "baseline_std": std,
                    "zscore": zscore,
                    "threshold": self.min_abs_z,
                },
            ),
        )


class ScalarRegimeEvidenceProvider:
    """Classify one supplied scalar metric into LOW / NORMAL / HIGH regimes."""

    def __init__(
        self,
        metric: str,
        *,
        low_threshold: float,
        high_threshold: float,
        source: str | None = None,
    ) -> None:
        low_threshold = _as_float(low_threshold, "low_threshold")
        high_threshold = _as_float(high_threshold, "high_threshold")
        if low_threshold >= high_threshold:
            raise ValueError("low_threshold must be below high_threshold")
        self.metric = metric
        self.low_threshold = low_threshold
        self.high_threshold = high_threshold
        self._source = source or f"regime:{metric}"

    @property
    def name(self) -> str:
        return self._source

    def collect_evidence(
        self,
        *,
        instrument: str,
        as_of: datetime,
        context: dict[str, Any],
    ) -> Sequence[Evidence]:
        metrics = context.get("metrics", {})
        if self.metric not in metrics:
            return ()
        value = _as_float(metrics[self.metric], "metric")
        if value < self.low_threshold:
            regime = "LOW"
        elif value > self.high_threshold:
            regime = "HIGH"
        else:
            regime = "NORMAL"

        return (
            Evidence(
                domain=EvidenceDomain.REGIME,
                source=self._source,
                summary=f"{self.metric} regime is {regime}",
                observed_at=as_of,
                confidence=1.0,
                directional_score=0.0,
                metadata={
                    "instrument": instrument,
                    "metric": self.metric,
                    "value": value,
                    "regime": regime,
                    "low_threshold": self.low_threshold,
                    "high_threshold": self.high_threshold,
                },
            ),
        )
