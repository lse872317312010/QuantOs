"""Point-in-time snapshot assembly across registered analytical sources."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .catalog import AnalyticalCatalog, SourceAvailabilityError
from .models import DataQualityReport, MarketSnapshot
from .quality import assess_data_quality


@dataclass(frozen=True, slots=True)
class SnapshotSourceQuery:
    """Required value fields contributed by one registered source to a snapshot."""

    source_id: str
    timestamp_column: str
    instrument_column: str
    value_columns: tuple[str, ...]
    prefix: str = ""

    def value_key(self, column: str) -> str:
        return f"{self.prefix}{column}"


class SnapshotBuilder:
    """Assemble reproducible as-of views without looking beyond the requested timestamp."""

    def __init__(self, catalog: AnalyticalCatalog) -> None:
        self.catalog = catalog

    def build(
        self,
        instrument_id: str,
        *,
        as_of: datetime,
        sources: tuple[SnapshotSourceQuery, ...],
    ) -> MarketSnapshot:
        if as_of.tzinfo is None:
            raise ValueError("as_of must be timezone-aware")

        # Resolve the output schema before any reads. Otherwise, the same key
        # can silently change provenance as sources appear or disappear.
        keys: set[str] = set()
        for spec in sources:
            for column in spec.value_columns:
                key = spec.value_key(column)
                if key in keys:
                    raise ValueError(f"duplicate snapshot field: {key}")
                keys.add(key)

        values: dict[str, Any] = {}
        quality_reports: list[DataQualityReport] = []
        used_sources: list[str] = []
        registrations = self.catalog.registered_sources(tuple(spec.source_id for spec in sources))

        for spec in sources:
            registration = registrations.get(spec.source_id)
            if registration is None:
                quality_reports.append(
                    DataQualityReport.unavailable(spec.source_id, as_of, "unregistered data source")
                )
                continue
            source = registration.source

            try:
                rows = self.catalog.query_as_of(
                    spec.source_id,
                    as_of=as_of,
                    timestamp_column=spec.timestamp_column,
                    instrument_column=spec.instrument_column,
                    instrument_id=instrument_id,
                    columns=(spec.timestamp_column, *spec.value_columns),
                    limit=1,
                    registration=registration,
                )
            except (SourceAvailabilityError, KeyError) as exc:
                quality_reports.append(DataQualityReport.unavailable(spec.source_id, as_of, str(exc)))
                continue
            if not rows:
                quality_reports.append(
                    assess_data_quality(
                        source,
                        as_of=as_of,
                        last_event_at=None,
                        observed_count=0,
                    )
                )
                continue

            row = rows[0]
            event_time = row[spec.timestamp_column]
            invalid = [
                column for column in spec.value_columns
                if row[column] is None
                or (isinstance(row[column], float) and not math.isfinite(row[column]))
            ]
            if invalid:
                # Do not skip to an older observation or publish partial values
                # as healthy evidence when the latest required payload is unusable.
                quality_reports.append(DataQualityReport.unavailable(
                    spec.source_id, as_of, f"unusable values: {', '.join(invalid)}",
                ))
                continue
            for column in spec.value_columns:
                values[spec.value_key(column)] = row[column]

            quality_reports.append(
                assess_data_quality(
                    source,
                    as_of=as_of,
                    last_event_at=event_time,
                    observed_count=1,
                )
            )
            used_sources.append(spec.source_id)

        return MarketSnapshot(
            instrument_id=instrument_id,
            as_of=as_of,
            values=values,
            source_ids=tuple(used_sources),
            quality=tuple(quality_reports),
        )
