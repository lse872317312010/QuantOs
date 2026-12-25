"""Catalog-wide source health reporting."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from .catalog import AnalyticalCatalog, RegisteredSource, SourceAvailabilityError
from .models import DataQualityReport
from .quality import assess_data_quality


def catalog_health(
    catalog: AnalyticalCatalog,
    *,
    as_of: datetime,
    instrument_id: str | None = None,
    source_ids: tuple[str, ...] | None = None,
) -> list[DataQualityReport]:
    """Assess the latest visible event per source, optionally for one exact instrument."""
    if as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    if instrument_id is not None and (
        not isinstance(instrument_id, str) or not instrument_id.strip()
    ):
        raise ValueError("instrument_id must be a nonblank string")
    if source_ids is not None and (
        not isinstance(source_ids, tuple)
        or not source_ids
        or any(not isinstance(key, str) or not key.strip() for key in source_ids)
    ):
        raise ValueError("source_ids must be a nonempty tuple of nonblank strings")

    registrations = catalog.registered_sources(source_ids)
    keys = registrations.keys() if source_ids is None else dict.fromkeys(source_ids)
    reports: list[DataQualityReport] = []
    for key in keys:
        registration = registrations.get(key)
        if registration is None:
            report = DataQualityReport.unavailable(key, as_of, "unregistered data source")
        else:
            report = _source_health(catalog, registration, as_of, instrument_id)
        if instrument_id is not None:
            report = replace(report, metadata={**report.metadata, "instrument_id": instrument_id})
        reports.append(report)
    return reports


def _source_health(
    catalog: AnalyticalCatalog, registration: RegisteredSource, as_of: datetime,
    instrument_id: str | None,
) -> DataQualityReport:
    source = registration.source
    if not isinstance(source.metadata, dict):
        return DataQualityReport.unavailable(source.source_id, as_of, "invalid source metadata")
    timestamp_column = str(source.metadata.get("timestamp_column", "ts_event"))
    try:
        rows = catalog.query_as_of(
            source.source_id,
            as_of=as_of,
            timestamp_column=timestamp_column,
            instrument_id=instrument_id,
            instrument_column="instrument_id" if instrument_id is not None else None,
            require_text_instrument=instrument_id is not None,
            columns=(timestamp_column,),
            limit=1,
            registration=registration,
        )
    except (SourceAvailabilityError, KeyError) as exc:
        return DataQualityReport.unavailable(source.source_id, as_of, str(exc))
    return assess_data_quality(
        source,
        as_of=as_of,
        last_event_at=rows[0][timestamp_column] if rows else None,
        observed_count=1 if rows else 0,
    )
