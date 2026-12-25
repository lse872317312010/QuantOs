"""Data freshness and completeness assessment."""

from __future__ import annotations

from datetime import datetime
from numbers import Integral

from quantos.time import DEFAULT_STALE_AFTER_INTERVALS, as_utc

from .models import DataQualityReport, DataQualityState, DataSource, _finite_number


def _check_count(name: str, count: int) -> None:
    if isinstance(count, bool) or not isinstance(count, Integral) or count < 0:
        raise ValueError(f"{name} must be a non-negative integer")


def assess_data_quality(
    source: DataSource,
    *,
    as_of: datetime,
    last_event_at: datetime | None,
    observed_count: int,
    expected_count: int | None = None,
    stale_after_intervals: float = DEFAULT_STALE_AFTER_INTERVALS,
) -> DataQualityReport:
    """Assess a source without inventing data when observations are missing."""
    as_of = as_utc(as_of)
    if last_event_at is not None:
        last_event_at = as_utc(last_event_at)
    _check_count("observed_count", observed_count)
    if expected_count is not None:
        _check_count("expected_count", expected_count)
    if not _finite_number(stale_after_intervals) or stale_after_intervals <= 0:
        raise ValueError("stale_after_intervals must be positive and finite")

    completeness = None
    if expected_count is not None:
        completeness = 1.0 if observed_count >= expected_count else observed_count / expected_count

    if last_event_at is None:
        return DataQualityReport(
            source_id=source.source_id,
            as_of=as_of,
            state=DataQualityState.UNAVAILABLE,
            freshness_s=None,
            completeness=completeness,
            issues=("no observations",),
        )

    # Never turn a future observation into a healthy zero-age observation.
    if last_event_at > as_of:
        return DataQualityReport.unavailable(
            source.source_id, as_of, "last event is after as_of"
        )

    freshness_s = (as_of - last_event_at).total_seconds()
    issues: list[str] = []

    stale_limit = None
    if source.expected_interval_s is not None:
        stale_limit = source.expected_interval_s * stale_after_intervals
        if not _finite_number(stale_limit) or stale_limit <= 0:
            raise ValueError("stale limit must be positive and finite")

    if stale_limit is not None and freshness_s > stale_limit:
        state = DataQualityState.STALE
        issues.append(f"freshness {freshness_s:.3f}s exceeds {stale_limit:.3f}s")
    elif completeness is not None and completeness < 1.0:
        state = DataQualityState.INCOMPLETE
        issues.append(f"completeness {completeness:.3f} below 1.0")
    else:
        state = DataQualityState.HEALTHY

    return DataQualityReport(
        source_id=source.source_id,
        as_of=as_of,
        state=state,
        freshness_s=freshness_s,
        completeness=completeness,
        last_event_at=last_event_at,
        issues=tuple(issues),
    )
