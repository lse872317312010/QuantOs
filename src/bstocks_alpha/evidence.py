"""bStocks-specific evidence providers built on generic QuantOs snapshots."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from math import isfinite
from pathlib import Path
from re import fullmatch
from typing import Any

import polars as pl

from bstocks_alpha.capture_time import ISO_CAPTURE_PATTERN
from quantos.contracts import Evidence, EvidenceDomain
from quantos.data import DataQualityState, MarketSnapshot
from quantos.time import as_utc

from .data_plane import BOOK_SOURCE_ID, REFERENCE_SOURCE_ID
from .features.basis import quote_basis


def _paired_capture(snapshot: MarketSnapshot, as_of: datetime) -> dict[str, int | str]:
    """Check two projections of a single registered capture at this review cutoff."""
    cutoff = as_utc(as_of)
    sources = {BOOK_SOURCE_ID, REFERENCE_SOURCE_ID}
    if snapshot.as_of != cutoff:
        raise ValueError("paired snapshot must be built at the review cutoff")
    if len(snapshot.source_ids) != 2 or set(snapshot.source_ids) != sources:
        raise ValueError("paired snapshot requires both bStocks sources")
    if len(snapshot.quality) != 2 or {q.source_id for q in snapshot.quality} != sources:
        raise ValueError("paired snapshot requires both quality reports")

    values = snapshot.values
    book = values.get("book.capture_sequence")
    ref = values.get("ref.capture_sequence")
    if type(book) is not int or type(ref) is not int or not 1 <= book < 2**63 or book != ref:
        raise ValueError("book and reference must share a capture sequence")
    available = as_utc(values.get("book.ts_available"))
    if available > cutoff or available != as_utc(values.get("ref.ts_available")):
        raise ValueError("book and reference must share a visible capture time")
    for report in snapshot.quality:
        if (
            report.as_of != cutoff
            or report.state == DataQualityState.UNAVAILABLE
            or report.last_event_at is None
            or report.last_event_at > available
            or report.freshness_s != (cutoff - report.last_event_at).total_seconds()
        ):
            raise ValueError("paired quality report is unavailable or has inconsistent clocks")
    return {"capture_sequence": book, "capture_available_at": available.isoformat()}


class BStocksBasisEvidenceProvider:
    """Convert current book/reference state into directional microstructure evidence."""

    def __init__(self, *, require_paired_capture: bool = False) -> None:
        self.require_paired_capture = require_paired_capture

    @property
    def name(self) -> str:
        return "binance-bstocks-basis"

    def collect_evidence(
        self,
        *,
        instrument: str,
        as_of: datetime,
        context: dict[str, Any],
    ) -> Sequence[Evidence]:
        snapshot = context.get("snapshot")
        if not isinstance(snapshot, MarketSnapshot):
            raise TypeError("context['snapshot'] must be a MarketSnapshot")
        snapshot.require_for_review(instrument, as_of)

        if self.require_paired_capture:
            capture = _paired_capture(snapshot, as_of)
            required = ("book.bid", "book.ask", "ref.reference_price")
        else:
            capture = {}
            required = ("book_bid", "book_ask", "reference_price")
        prices = tuple(snapshot.values.get(key) for key in required)
        if any(price is None for price in prices):
            return ()

        quote = quote_basis(*prices)
        long_edge_bps = quote.long_edge_bps
        short_edge_bps = quote.short_edge_bps

        if long_edge_bps >= short_edge_bps:
            stance = "LONG"
            edge_bps = long_edge_bps
            directional_score = min(1.0, max(0.0, edge_bps / 100.0))
        else:
            stance = "SHORT"
            edge_bps = short_edge_bps
            directional_score = -min(1.0, max(0.0, edge_bps / 100.0))

        quality_scores = [
            {
                DataQualityState.HEALTHY: 1.0,
                DataQualityState.DEGRADED: 0.7,
                DataQualityState.INCOMPLETE: 0.5,
                DataQualityState.STALE: 0.2,
                DataQualityState.UNAVAILABLE: 0.0,
            }[report.state]
            for report in snapshot.quality
        ]
        confidence = min(quality_scores) if quality_scores else 0.5

        return (
            Evidence(
                domain=EvidenceDomain.MICROSTRUCTURE,
                source=self.name,
                summary=f"{stance} convergence edge {edge_bps:.2f} bps",
                observed_at=snapshot.as_of,
                confidence=confidence,
                directional_score=directional_score,
                metadata={
                    "instrument": instrument,
                    **capture,
                    "basis_bps": quote.basis_bps,
                    "long_edge_bps": long_edge_bps,
                    "short_edge_bps": short_edge_bps,
                    "preferred_side": stance,
                    "gross_convergence_edge_bps": edge_bps,
                },
            ),
        )


def _gate_number(field: str, raw: Any) -> int | float:
    """Check the original decimal before rounding to the report's numeric type."""
    text = str(raw)
    if not text.isascii() or "_" in text:  # Decimal silently drops underscores.
        raise ValueError(f"invalid promotion gate {field}")
    try:
        number = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"invalid promotion gate {field}") from None
    if not number.is_finite() or not isfinite(float(number)):
        raise ValueError(f"non-finite promotion gate {field}")
    if field in ("horizon_s", "selected_folds", "test_market_dates"):
        minimum = 1 if field == "horizon_s" else 0
        if number != number.to_integral_value() or not minimum <= number < 2**63:
            raise ValueError(f"invalid promotion gate {field}")
        return int(number)
    if field in ("positive_oos_fold_rate", "train_fdr_q_value") and not 0 <= number <= 1:
        raise ValueError(f"promotion gate {field} must be between 0 and 1")
    value = float(number)
    # Gate cells use the decimal spelling of the writer's Float64 thresholds.
    if field == "threshold_bps" and (value <= 0 or Decimal(str(value)) != number):
        raise ValueError("invalid or lossy promotion gate threshold_bps")
    return value


class BStocksResearchGateEvidenceProvider:
    """Expose Research 008 promotion state as strategy evidence for the active signal cell."""

    def __init__(self, promotion_gate_path: str | Path) -> None:
        self.path = Path(promotion_gate_path)

    @property
    def name(self) -> str:
        return "binance-bstocks-research-gate"

    def collect_evidence(
        self,
        *,
        instrument: str,
        as_of: datetime,
        context: dict[str, Any],
    ) -> Sequence[Evidence]:
        if not self.path.exists():
            return ()

        required_context = ("horizon_s", "market_session", "preferred_side", "threshold_bps")
        if any(key not in context for key in required_context):
            return ()

        # Inference can round a fractional horizon or an out-of-range rate.
        frame = pl.read_csv(self.path, raise_if_empty=False, infer_schema=False)
        if frame.is_empty():
            return ()
        required_columns = {
            "horizon_s",
            "market_session",
            "preferred_side",
            "threshold_bps",
            "research_state",
        }
        if not required_columns.issubset(frame.columns):
            raise ValueError("promotion gate is missing required research columns")
        if "available_at" not in frame.columns:
            raise ValueError("promotion gate lacks available_at; rerun bstocks-analyze from observations")

        horizon = _gate_number("horizon_s", context["horizon_s"])
        threshold = _gate_number("threshold_bps", context["threshold_bps"])
        cells = frame.filter(
            (pl.col("market_session") == str(context["market_session"]))
            & (pl.col("preferred_side") == str(context["preferred_side"]))
        )
        matched = []
        for cell in cells.iter_rows(named=True):
            try:
                saved_horizon = _gate_number("horizon_s", cell["horizon_s"])
                saved_threshold = _gate_number("threshold_bps", cell["threshold_bps"])
            except ValueError:
                continue  # An invalid key cannot identify this cell.
            if saved_horizon == horizon and saved_threshold == threshold:
                matched.append(cell)
        if not matched:
            return ()
        if len(matched) != 1:
            raise ValueError("ambiguous promotion gate: expected one row per research cell")
        row = matched[0]
        timestamp = row["available_at"]
        if not timestamp or not fullmatch(ISO_CAPTURE_PATTERN, timestamp):
            raise ValueError("promotion gate available_at must be a lossless timezone-aware timestamp")
        try:
            available_at = datetime.fromisoformat(timestamp).astimezone(UTC)
        except (ValueError, OverflowError):
            raise ValueError("invalid promotion gate available_at") from None
        if as_of.utcoffset() is None:
            raise ValueError("promotion gate as_of must be timezone-aware")
        if available_at > as_of.astimezone(UTC):
            return ()

        # Inspect metrics only after the selected report is available.
        metrics = {}
        for key in (
            "selected_folds",
            "test_market_dates",
            "mean_oos_daily_net_bps",
            "median_oos_daily_net_bps",
            "positive_oos_fold_rate",
            "train_fdr_q_value",
        ):
            if key in row:
                metrics[key] = _gate_number(key, row[key]) if row[key] is not None else None
        state = str(row["research_state"])
        positive_rate = metrics.get("positive_oos_fold_rate")
        confidence = {
            "RESEARCH_CANDIDATE": float(positive_rate) if positive_rate is not None else 0.8,
            "OOS_WEAK": 0.35,
            "INSUFFICIENT_OOS_HISTORY": 0.2,
            "INSUFFICIENT_WALK_FORWARD": 0.15,
            "REJECTED_TRAIN": 0.05,
        }.get(state, 0.1)
        confidence = min(1.0, max(0.0, confidence))

        side = str(context["preferred_side"])
        if state == "RESEARCH_CANDIDATE":
            if side not in ("LONG", "SHORT"):
                raise ValueError("invalid promotion gate preferred_side")
            directional_score = confidence if side == "LONG" else -confidence
        else:
            directional_score = 0.0

        metadata = {
            "instrument": instrument,
            "model_scope": "bstocks-cross-sectional",
            "research_state": state,
            "horizon_s": horizon,
            "market_session": str(context["market_session"]),
            "preferred_side": side,
            "threshold_bps": threshold,
            **metrics,
        }

        return (
            Evidence(
                domain=EvidenceDomain.STRATEGY,
                source=self.name,
                summary=f"research validation state {state}",
                observed_at=available_at,
                confidence=confidence,
                directional_score=directional_score,
                metadata=metadata,
            ),
        )
