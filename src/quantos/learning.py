"""Learning-domain contracts, not a graph store, agent runtime or backtest engine.

EvidenceLink refers to the platform's existing Evidence by identifier. Storage,
retrieval, orchestration and scoring remain responsibilities of upstream adapters.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from math import isfinite
from typing import Self


class KnowledgeKind(StrEnum):
    OBSERVATION = "OBSERVATION"
    INTERPRETATION = "INTERPRETATION"
    STATISTICAL_ASSOCIATION = "STATISTICAL_ASSOCIATION"
    CAUSAL_HYPOTHESIS = "CAUSAL_HYPOTHESIS"


class EvidenceRole(StrEnum):
    SUPPORTS = "SUPPORTS"
    CONTRADICTS = "CONTRADICTS"
    CONTEXT = "CONTEXT"


class ScoringStatus(StrEnum):
    PENDING_HORIZON = "PENDING_HORIZON"
    PENDING_OUTCOME = "PENDING_OUTCOME"
    PENDING_AVAILABILITY = "PENDING_AVAILABILITY"
    READY = "READY"


def _utc(value: datetime) -> datetime:
    """Normalize actual instants before comparing or subtracting them."""
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(UTC)


def _text(*values: str) -> None:
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError("text fields must not be blank")


def _strings(values: tuple[str, ...]) -> None:
    if not isinstance(values, tuple) or not values:
        raise ValueError("a non-empty immutable tuple is required")
    _text(*values)


@dataclass(frozen=True, slots=True)
class EvidenceLink:
    """Provenance for one version of an Evidence item; not proof it is true."""

    evidence_id: str
    source_uri: str
    source_family: str
    content_sha256: str
    published_at: datetime
    first_seen_at: datetime
    recorded_at: datetime
    kind: KnowledgeKind
    role: EvidenceRole

    def __post_init__(self) -> None:
        _text(self.evidence_id, self.source_uri, self.source_family, self.content_sha256)
        if len(self.content_sha256) != 64 or any(
            c not in "0123456789abcdef" for c in self.content_sha256
        ):
            raise ValueError("content_sha256 must be a lowercase SHA-256 digest")
        for field in ("published_at", "first_seen_at", "recorded_at"):
            object.__setattr__(self, field, _utc(getattr(self, field)))
        if self.recorded_at < self.first_seen_at:
            raise ValueError("recorded_at cannot precede first_seen_at")
        if not isinstance(self.kind, KnowledgeKind) or not isinstance(self.role, EvidenceRole):
            raise TypeError("kind and role must use the declared enums")

    @property
    def available_at(self) -> datetime:
        """Conservative availability for live/paper knowledge, including extraction time."""
        return max(self.published_at, self.first_seen_at, self.recorded_at)


@dataclass(frozen=True, slots=True)
class SessionCloseHorizon:
    """Count scheduled regular closes after registration using a pinned upstream calendar."""

    calendar_name: str
    sessions: int
    calendar_version: str
    schedule_start: date
    schedule_end: date

    def __post_init__(self) -> None:
        _text(self.calendar_name, self.calendar_version)
        if type(self.sessions) is not int or self.sessions < 1:
            raise ValueError("sessions must be a positive integer")
        if type(self.schedule_start) is not date or type(self.schedule_end) is not date:
            raise ValueError("schedule coverage requires session dates")
        if self.schedule_start >= self.schedule_end:
            raise ValueError("schedule coverage must have distinct ordered dates")

    @classmethod
    def from_calendar(
        cls, calendar_name: str, sessions: int, *,
        start: date | None = None, end: date | None = None,
    ) -> Self:
        """Capture the provider's actual version and coverage, including its defaults."""
        import exchange_calendars as xcals

        calendar = xcals.get_calendar(calendar_name, start=start, end=end)
        return cls(
            calendar.name, sessions, xcals.__version__,
            start if start is not None else calendar.first_session.date(),
            end if end is not None else calendar.last_session.date(),
        )

    def target_after(self, registered_at: datetime) -> datetime:
        """Resolve once at registration. The first eligible close is strictly in the future."""
        import exchange_calendars as xcals

        instant = _utc(registered_at)
        if xcals.__version__ != self.calendar_version:
            raise ValueError("calendar version differs from the pre-registered horizon")
        calendar = xcals.get_calendar(
            self.calendar_name, start=self.schedule_start, end=self.schedule_end,
        )
        # An omitted earlier session may close on the following local date on overnight venues.
        first_close_date = self.schedule_start + timedelta(days=calendar.close_offset)
        if (
            instant < calendar.first_session_open
            and instant.astimezone(calendar.tz).date() < first_close_date
        ):
            raise ValueError("registration precedes schedule coverage")
        closes = calendar.closes
        first = int(closes.searchsorted(instant, side="right"))
        target = first + self.sessions - 1
        if target >= len(closes):
            raise ValueError("schedule coverage has too few future closes for this horizon")
        return closes.iloc[target].to_pydatetime().astimezone(UTC)


@dataclass(frozen=True, slots=True)
class HypothesisSpec:
    """A falsifiable, versioned research specification frozen before evaluation."""

    hypothesis_id: str
    version: int
    registered_at: datetime
    claim: str
    mechanism: str
    instruments: tuple[str, ...]
    horizon_seconds: int | None
    signal_definition: str
    benchmark: str
    falsification_rule: str
    counterarguments: tuple[str, ...]
    evidence: tuple[EvidenceLink, ...]
    session_horizon: SessionCloseHorizon | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "registered_at", _utc(self.registered_at))
        _text(
            self.hypothesis_id, self.claim, self.mechanism, self.signal_definition,
            self.benchmark, self.falsification_rule,
        )
        _strings(self.instruments)
        _strings(self.counterarguments)
        if type(self.version) is not int or self.version < 1:
            raise ValueError("version must be a positive integer")
        if self.session_horizon is None:
            if type(self.horizon_seconds) is not int or self.horizon_seconds < 1:
                raise ValueError("horizon_seconds must be a positive integer")
        elif self.horizon_seconds is not None or not isinstance(
            self.session_horizon, SessionCloseHorizon,
        ):
            raise ValueError("a session horizon must replace the elapsed horizon")
        if not isinstance(self.evidence, tuple) or not self.evidence:
            raise ValueError("evidence must be a non-empty immutable tuple")
        if any(not isinstance(item, EvidenceLink) for item in self.evidence):
            raise ValueError("evidence must contain EvidenceLink values")
        ids = [item.evidence_id for item in self.evidence]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate evidence identifiers")
        if any(item.available_at > self.registered_at for item in self.evidence):
            raise ValueError("evidence was unavailable when the hypothesis was registered")

    @property
    def source_family_count(self) -> int:
        """Count attributed origins, not independent confirmations or a confidence score."""
        return len({item.source_family for item in self.evidence})


@dataclass(frozen=True, slots=True)
class ForecastRegistration:
    """An immutable probability prediction, distinct from an investment instruction."""

    forecast_id: str
    hypothesis: HypothesisSpec
    registered_at: datetime
    target_end: datetime
    event_definition: str
    probability: float

    def __post_init__(self) -> None:
        _text(self.forecast_id, self.event_definition)
        object.__setattr__(self, "registered_at", _utc(self.registered_at))
        object.__setattr__(self, "target_end", _utc(self.target_end))
        if not isinstance(self.hypothesis, HypothesisSpec):
            raise TypeError("hypothesis must be a HypothesisSpec")
        if self.registered_at < self.hypothesis.registered_at:
            raise ValueError("forecast cannot precede its hypothesis")
        rule = self.hypothesis.session_horizon
        if rule is None:
            elapsed = (self.target_end - self.registered_at).total_seconds()
            matches = elapsed == self.hypothesis.horizon_seconds
        else:
            matches = self.target_end == rule.target_after(self.registered_at)
        if not matches:
            raise ValueError("target_end must match the pre-registered horizon")
        if isinstance(self.probability, bool) or not isfinite(self.probability):
            raise ValueError("probability must be finite")
        if not 0 <= self.probability <= 1:
            raise ValueError("probability must be between 0 and 1")


@dataclass(frozen=True, slots=True)
class OutcomeObservation:
    """A finalized binary label from an explicitly versioned source."""

    forecast_id: str
    target_end: datetime
    available_at: datetime
    occurred: bool
    source_uri: str
    dataset_version: str

    def __post_init__(self) -> None:
        _text(self.forecast_id, self.source_uri, self.dataset_version)
        object.__setattr__(self, "target_end", _utc(self.target_end))
        object.__setattr__(self, "available_at", _utc(self.available_at))
        if self.available_at < self.target_end:
            raise ValueError("a finalized outcome cannot be available before its window closes")
        if type(self.occurred) is not bool:
            raise ValueError("occurred must be a finalized boolean label")


def scoring_status(
    forecast: ForecastRegistration,
    outcome: OutcomeObservation | None,
    *,
    as_of: datetime,
) -> ScoringStatus:
    """Gate mature labels; use an upstream metric library for actual calibration scores."""
    as_of = _utc(as_of)
    if outcome is not None and (
        outcome.forecast_id != forecast.forecast_id or outcome.target_end != forecast.target_end
    ):
        raise ValueError("outcome does not belong to this forecast and horizon")
    if as_of < forecast.target_end:
        return ScoringStatus.PENDING_HORIZON
    if outcome is None:
        return ScoringStatus.PENDING_OUTCOME
    if outcome.available_at > as_of:
        return ScoringStatus.PENDING_AVAILABILITY
    return ScoringStatus.READY
