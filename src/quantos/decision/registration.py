"""Opt-in, offline P3 registration rehearsal. No production writer is connected."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from quantos.contracts import DecisionCandidate, DecisionState, Evidence, RiskAssessment
from quantos.learning import (
    ForecastRegistration,
    HypothesisSpec,
    KnowledgeKind,
    SessionCloseHorizon,
)
from quantos.time import as_utc


def _now() -> datetime:
    return datetime.now(UTC)


def _required(*values: str) -> None:
    if not all(isinstance(v, str) and v and v.strip() == v for v in values):
        raise ValueError("nonempty text without surrounding whitespace required")


def _iso(value: date) -> str:
    if not isinstance(value, date):
        raise TypeError("unsupported journal value")
    return value.isoformat()


def _encode(value: object) -> str:
    return json.dumps(value, sort_keys=True, allow_nan=False, default=_iso, separators=(",", ":"))


def _digest(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def cited_evidence(
    hypothesis: HypothesisSpec, candidate: DecisionCandidate,
) -> tuple[Evidence, ...]:
    """Match the sources on a candidate, in hypothesis citation order."""
    if hypothesis.instruments != (candidate.instrument,):
        raise ValueError("citation instrument mismatch")
    result = []
    if candidate.as_of > hypothesis.registered_at:
        raise ValueError("draft predates its candidate")
    # Match frozen provenance, never a summary, confidence or directional score.
    for link in hypothesis.evidence:
        matches = [
            e for e in candidate.evidence if e.metadata.get("evidence_id") == link.evidence_id
        ]
        if len(matches) != 1:
            raise ValueError("missing or ambiguous citation")
        item = matches[0]
        # The source fixes the kind, the hypothesis chooses the role.
        # Legacy providers without a kind can supply observations only.
        source_kind = item.metadata.get("kind", KnowledgeKind.OBSERVATION.value)
        if (
            source_kind != link.kind.value
            or link.available_at > candidate.as_of
            or item.available_at != link.available_at
            or item.observed_at != link.published_at
            or item.metadata.get("version_id") != link.content_sha256
            or item.metadata.get("source_family") != link.source_family
            or item.metadata.get("canonical_uri") != link.source_uri
            or item.metadata.get("first_seen_at") != link.first_seen_at.isoformat()
            or item.metadata.get("recorded_at") != link.recorded_at.isoformat()
        ):
            raise ValueError("citation provenance mismatch")
        result.append(item)
    return tuple(result)


@dataclass(frozen=True, slots=True)
class ForecastDraft:
    """Bound reviewed inputs by draft time and revisions by the prior registration receipt."""

    forecast_id: str
    hypothesis: HypothesisSpec
    event_definition: str
    probability: float
    input_version: str
    rule_version: str
    model_version: str
    prompt_version: str
    supersedes: str | None = None
    supersedes_digest: str | None = None
    register_before: datetime | None = None

    def __post_init__(self) -> None:
        if self.register_before is not None:
            limit = as_utc(self.register_before)
            # The journal reads ISO timestamps back at Python datetime precision.
            stored = datetime.combine(limit.date(), limit.timetz())
            if stored != limit:
                raise ValueError("registration deadline must be exact in microseconds")
            if limit <= self.hypothesis.registered_at:
                raise ValueError("registration deadline must be after draft time")
            object.__setattr__(self, "register_before", stored)

    def _proposal(self, candidate: DecisionCandidate) -> dict:
        _required(
            self.forecast_id,
            self.hypothesis.hypothesis_id,
            self.event_definition,
            self.input_version,
            self.rule_version,
            self.model_version,
            self.prompt_version,
        )
        if self.supersedes is not None:
            _required(self.supersedes)
        if self.supersedes_digest is not None:
            _required(self.supersedes_digest)
        if type(self.probability) not in (int, float) or not 0 <= self.probability <= 1:
            raise ValueError("invalid probability")
        if (
            candidate.state is not DecisionState.CANDIDATE
            or not isinstance(candidate.risk, RiskAssessment)
            or candidate.risk.blockers
            or self.hypothesis.instruments != (candidate.instrument,)
        ):
            raise ValueError("blocked or mismatched candidate")
        cited_evidence(self.hypothesis, candidate)
        proposal = asdict(self)
        if self.register_before is None:
            # Keep the exact historical representation for unbounded rehearsals.
            del proposal["register_before"]
        proposal["draft_at"] = proposal["hypothesis"].pop("registered_at")
        # Bind the entire reviewed snapshot without storing free-form source text twice.
        proposal["candidate_sha256"] = _digest(_encode(asdict(candidate)))
        proposal["as_of"] = candidate.as_of
        return proposal

    def proposal_for_review(self, candidate: DecisionCandidate) -> tuple[dict, str]:
        """Return the exact JSON fields and digest that the journal will check."""
        if (self.supersedes is None) != (self.supersedes_digest is None):
            raise ValueError("supply predecessor digest and ID together")
        encoded = _encode(self._proposal(candidate))
        return json.loads(encoded), _digest(encoded)

    def fingerprint(self, candidate: DecisionCandidate) -> str:
        return self.proposal_for_review(candidate)[1]


@dataclass(frozen=True, slots=True)
class ReviewReceipt:
    """Record an external decision. The caller is responsible for authenticating the reviewer."""

    reviewer: str
    reviewed_at: datetime
    proposal_sha256: str
    approved: bool

    def __post_init__(self) -> None:
        _required(self.reviewer, self.proposal_sha256)
        object.__setattr__(self, "reviewed_at", as_utc(self.reviewed_at))


@dataclass(frozen=True, slots=True)
class JournalEntry:
    """A journal result carries its global append position beside the original digest."""

    forecast_id: str
    kind: str
    hypothesis_id: str
    version: int
    recorded_at: datetime
    target_end: datetime
    payload: str
    # Position is separate from event identity and absent on uncommitted drafts.
    sequence: int | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if self.sequence is not None and (type(self.sequence) is not int or self.sequence < 1):
            raise ValueError("expected positive integer journal sequence")

    @property
    def digest(self) -> str:
        # Preserve historical receipts, including predecessor and withdrawal links.
        event = asdict(self)
        del event["sequence"]
        return _digest(_encode(event))


# REPLACE deletes conflicting rows without firing DELETE triggers on connections
# with recursive_triggers off. Reject conflicts before SQLite resolves them.
_REPLACE_GUARD = """
CREATE TRIGGER IF NOT EXISTS prevent_event_replace BEFORE INSERT ON forecast_events
WHEN EXISTS (
    SELECT 1 FROM forecast_events
    WHERE sequence = NEW.sequence
       OR (forecast_id = NEW.forecast_id AND kind = NEW.kind)
       OR (hypothesis_id = NEW.hypothesis_id AND version = NEW.version AND kind = NEW.kind)
)
BEGIN SELECT RAISE(ABORT, 'append-only'); END;
"""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS forecast_events (
    forecast_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('register', 'withdraw')),
    hypothesis_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version > 0),
    recorded_at TEXT NOT NULL,
    target_end TEXT NOT NULL,
    payload TEXT NOT NULL,
    digest TEXT NOT NULL,
    sequence INTEGER PRIMARY KEY,
    UNIQUE (forecast_id, kind),
    UNIQUE (hypothesis_id, version, kind)
);
CREATE TRIGGER IF NOT EXISTS prevent_event_change BEFORE UPDATE ON forecast_events
BEGIN SELECT RAISE(ABORT, 'append-only'); END;
CREATE TRIGGER IF NOT EXISTS prevent_event_delete BEFORE DELETE ON forecast_events
BEGIN SELECT RAISE(ABORT, 'append-only'); END;
""" + _REPLACE_GUARD


@contextmanager
def _open(path: Path, *, create: bool = False) -> Iterator[sqlite3.Connection]:
    uri = path.as_uri() + ("?mode=rwc" if create else "?mode=rw")
    with closing(sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)) as db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA recursive_triggers=ON")
        yield db


def _read(row: tuple) -> JournalEntry:
    fid, kind, hid, version, at, target, payload, digest, sequence = row
    if sequence is None:
        raise ValueError("missing journal sequence")
    entry = JournalEntry(
        fid,
        kind,
        hid,
        version,
        as_utc(datetime.fromisoformat(at)),
        as_utc(datetime.fromisoformat(target)),
        payload,
        sequence,
    )
    if entry.digest != digest:
        raise ValueError("registration digest mismatch")
    return entry


def _withdrawal_payload(original: JournalEntry, reviewer: str, reason: str) -> str:
    _required(reviewer, reason)
    return _encode({"reviewer": reviewer, "reason": reason, "original": original.digest})


def _check_withdrawals(
    db: sqlite3.Connection, *, hypothesis_id: str | None = None, forecast_id: str | None = None,
) -> None:
    """Validate both ends in one transaction, even if the imported hypothesis ID is wrong."""
    rows = db.execute(
        """
        WITH affected AS (
            SELECT ? AS hypothesis_id
            UNION SELECT hypothesis_id FROM forecast_events WHERE forecast_id = ?
        ), related AS (
            SELECT forecast_id FROM forecast_events WHERE hypothesis_id IN affected
        )
        SELECT w.*, r.* FROM forecast_events AS w
        LEFT JOIN forecast_events AS r
          ON r.forecast_id = w.forecast_id AND r.kind = 'register'
        WHERE w.kind = 'withdraw' AND w.forecast_id IN related
        """,
        (hypothesis_id, forecast_id),
    )
    for row in rows:
        width = len(row) // 2
        withdrawal_row, original_row = row[:width], row[width:]
        withdrawn = _read(withdrawal_row)
        if original_row[0] is None:
            raise ValueError("withdrawal link missing registration")
        original = _read(original_row)
        try:
            payload = json.loads(withdrawn.payload)
            expected = _withdrawal_payload(original, payload["reviewer"], payload["reason"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("invalid withdrawal link payload") from exc
        if (
            withdrawn.payload != expected
            or withdrawn.hypothesis_id != original.hypothesis_id
            or withdrawn.version != original.version
            or withdrawn.target_end != original.target_end
            or withdrawn.recorded_at < original.recorded_at
            or withdrawal_row[-1] <= original_row[-1]
        ):
            raise ValueError("withdrawal link mismatch")


def _matches_horizon(entry: JournalEntry, hypothesis: dict) -> bool:
    seconds = hypothesis["horizon_seconds"]
    rule = hypothesis["session_horizon"]
    if rule is None:
        return (
            type(seconds) is int
            and seconds > 0
            and entry.target_end - entry.recorded_at == timedelta(seconds=seconds)
        )
    # Validate the saved contract without querying a newer calendar. The
    # independent receipt binds the exact close resolved at registration.
    SessionCloseHorizon(**{
        **rule,
        "schedule_start": date.fromisoformat(rule["schedule_start"]),
        "schedule_end": date.fromisoformat(rule["schedule_end"]),
    })
    return seconds is None and entry.target_end > entry.recorded_at


def _check_revision(entry: JournalEntry, previous: JournalEntry | None) -> None:
    """Recheck the stored proposal, review and predecessor without reissuing a receipt."""
    try:
        payload = json.loads(entry.payload)
        proposal = payload["proposal"]
        hypothesis = proposal["hypothesis"]
        receipt = payload["review"]
        review = ReviewReceipt(
            **{**receipt, "reviewed_at": datetime.fromisoformat(receipt["reviewed_at"])}
        )
        draft_at = as_utc(datetime.fromisoformat(proposal["draft_at"]))
        as_of = as_utc(datetime.fromisoformat(proposal["as_of"]))
        if "register_before" in proposal:
            limit = as_utc(datetime.fromisoformat(proposal["register_before"]))
            if entry.recorded_at >= limit:
                raise ValueError("registration outside approved window")
        if previous is None:
            linked = proposal.get("supersedes_digest") is None
        elif "supersedes_digest" in proposal:
            linked = proposal["supersedes_digest"] == previous.digest
        else:
            # Old histories used only IDs. Once a reviewed proposal binds the chain
            # (including null on a new first version), do not allow a downgrade.
            linked = "supersedes_digest" not in json.loads(previous.payload)["proposal"]
        valid = (
            proposal["forecast_id"] == entry.forecast_id
            and hypothesis["hypothesis_id"] == entry.hypothesis_id
            and type(hypothesis["version"]) is int
            and hypothesis["version"] == entry.version == (previous.version + 1 if previous else 1)
            and proposal["supersedes"] == (previous.forecast_id if previous else None)
            and linked
            and review.approved is True
            and review.proposal_sha256 == _digest(_encode(proposal))
            and as_of <= draft_at <= review.reviewed_at <= entry.recorded_at
            and (previous is None or previous.recorded_at <= review.reviewed_at)
            and _matches_horizon(entry, hypothesis)
        )
    except (KeyError, OverflowError, TypeError, ValueError) as exc:
        raise ValueError("invalid registration chain payload") from exc
    if not valid:
        raise ValueError("registration chain mismatch")


def _check_clock(previous: JournalEntry | None, entry: JournalEntry) -> None:
    if previous and previous.recorded_at > entry.recorded_at:
        raise ValueError("registration clock moved backwards")


def _check_history(
    db: sqlite3.Connection, *, hypothesis_id: str | None = None, forecast_id: str | None = None,
) -> None:
    _check_withdrawals(db, hypothesis_id=hypothesis_id, forecast_id=forecast_id)
    # A retry can supply a different hypothesis for an already registered ID.
    # Check both histories in the caller's transaction, in append order.
    rows = db.execute(
        """
        SELECT * FROM forecast_events
        WHERE hypothesis_id IN (
            SELECT ? UNION SELECT hypothesis_id FROM forecast_events WHERE forecast_id=?
        )
        ORDER BY hypothesis_id, sequence
        """,
        (hypothesis_id, forecast_id),
    )
    last_event = last_registration = None
    for row in rows:
        entry = _read(row)
        if last_event and entry.hypothesis_id != last_event.hypothesis_id:
            last_event = last_registration = None
        # Withdrawals advance the clock but never become revision predecessors.
        _check_clock(last_event, entry)
        last_event = entry
        if entry.kind == "register":
            _check_revision(entry, last_registration)
            last_registration = entry


def _insert(db: sqlite3.Connection, entry: JournalEntry) -> JournalEntry:
    if entry.sequence is not None:
        raise ValueError("journal sequence is assigned on append")
    latest = db.execute("SELECT * FROM forecast_events ORDER BY sequence DESC LIMIT 1").fetchone()
    _check_clock(_read(latest) if latest else None, entry)
    # Upgrade older rehearsals atomically with their first new append. Reads and
    # idempotent retries never change the schema. BEGIN IMMEDIATE holds the writer
    # lock, so give the BEFORE trigger an explicit sequence, not an undefined rowid.
    db.execute(_REPLACE_GUARD)
    sequence = latest[-1] + 1 if latest else 1
    cursor = db.execute(
        "INSERT INTO forecast_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            entry.forecast_id,
            entry.kind,
            entry.hypothesis_id,
            entry.version,
            entry.recorded_at.isoformat(),
            entry.target_end.isoformat(),
            entry.payload,
            entry.digest,
            sequence,
        ),
    )
    if cursor.rowcount != 1 or cursor.lastrowid != sequence:
        raise ValueError("journal append did not persist the assigned sequence")
    return replace(entry, sequence=sequence)


class ForecastJournal:
    """Single local authority for a rehearsal. Opening a missing file never creates it."""

    def __init__(self, path: Path):
        self.path = path.resolve()

    @classmethod
    def create(cls, path: Path) -> ForecastJournal:
        result = cls(path)
        # Exclusive creation prevents accidentally adopting an unrelated database.
        result.path.touch(mode=0o600, exist_ok=False)
        with _open(result.path, create=True) as db:
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "\nCOMMIT;")
        return result

    def entries(self, hypothesis_id: str) -> tuple[JournalEntry, ...]:
        _required(hypothesis_id)
        with _open(self.path) as db, db:
            db.execute("BEGIN")
            _check_history(db, hypothesis_id=hypothesis_id)
            rows = db.execute(
                "SELECT * FROM forecast_events WHERE hypothesis_id=? ORDER BY sequence",
                (hypothesis_id,),
            )
            return tuple(_read(row) for row in rows)

    def verify_recovery(self, receipts: tuple[str, ...]) -> int:
        """Check one read-only snapshot against independently kept event digests.

        Supply every committed event once, in global append order, through the
        intended recovery point. This neither repairs the file nor enables writes.
        """
        if not isinstance(receipts, tuple) or not receipts or not all(
            isinstance(digest, str) for digest in receipts
        ):
            raise ValueError("expected nonempty recovery receipts in append order")
        uri = self.path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db:
            db.execute("BEGIN")
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("journal integrity check failed")
            count, = db.execute("SELECT count(*) FROM forecast_events").fetchone()
            if count != len(receipts):
                raise ValueError("recovery receipt count mismatch")
            hypotheses = set()
            last_event = None
            rows = db.execute("SELECT * FROM forecast_events ORDER BY sequence")
            for sequence, row in enumerate(rows, start=1):
                if row[-1] != sequence:
                    raise ValueError("recovery sequence mismatch")
                entry = _read(row)
                if entry.digest != receipts[sequence - 1]:
                    raise ValueError(f"recovery receipt mismatch at sequence {sequence}")
                _check_clock(last_event, entry)
                last_event = entry
                hypotheses.add(entry.hypothesis_id)
            for hypothesis_id in hypotheses:
                _check_history(db, hypothesis_id=hypothesis_id)
            return count

    def register(
        self,
        draft: ForecastDraft,
        candidate: DecisionCandidate,
        review: ReviewReceipt,
    ) -> JournalEntry:
        proposal = draft._proposal(candidate)
        if (
            not isinstance(review, ReviewReceipt)
            or review.approved is not True
            or review.reviewed_at < draft.hypothesis.registered_at
        ):
            raise ValueError("approved review does not match the draft")
        legacy = review.proposal_sha256 != _digest(_encode(proposal))
        if legacy:
            # Reconstruct the old wire format solely for an exact, already committed retry.
            supplied = proposal.pop("supersedes_digest")
            if supplied is not None or review.proposal_sha256 != _digest(_encode(proposal)):
                raise ValueError("approved review does not match the draft")
        payload = _encode({"proposal": proposal, "review": asdict(review)})
        with _open(self.path) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _check_history(
                db, hypothesis_id=draft.hypothesis.hypothesis_id, forecast_id=draft.forecast_id,
            )
            row = db.execute(
                "SELECT * FROM forecast_events WHERE forecast_id=? AND kind='register'",
                (draft.forecast_id,),
            ).fetchone()
            if row:
                existing = _read(row)
                if existing.payload != payload:
                    raise ValueError("forecast identifier conflict")
                return existing
            if legacy:
                raise ValueError("legacy review only valid for an existing registration retry")

            h = draft.hypothesis
            row = db.execute(
                "SELECT * FROM forecast_events WHERE hypothesis_id=? AND kind='register' "
                "ORDER BY version DESC LIMIT 1",
                (h.hypothesis_id,),
            ).fetchone()
            head = _read(row) if row else None
            if (h.version, draft.supersedes) != (
                (head.version + 1, head.forecast_id) if head else (1, None)
            ):
                raise ValueError("stale predecessor or version conflict")
            if draft.supersedes_digest != (head.digest if head else None):
                raise ValueError("predecessor digest mismatch")
            now = _now()
            if review.reviewed_at > now or (head and head.recorded_at > review.reviewed_at):
                raise ValueError("future or stale review")
            if draft.register_before is not None and now >= draft.register_before:
                raise ValueError("approved registration window expired")
            # Both actual registrations are stamped inside the write transaction.
            hypothesis = replace(h, registered_at=now)
            target = (
                h.session_horizon.target_after(now)
                if h.session_horizon
                else now + timedelta(seconds=h.horizon_seconds)
            )
            forecast = ForecastRegistration(
                draft.forecast_id,
                hypothesis,
                now,
                target,
                draft.event_definition,
                draft.probability,
            )
            return _insert(
                db,
                JournalEntry(
                    forecast.forecast_id,
                    "register",
                    h.hypothesis_id,
                    h.version,
                    forecast.registered_at,
                    forecast.target_end,
                    payload,
                ),
            )

    def withdraw(self, forecast_id: str, *, reviewer: str, reason: str) -> JournalEntry:
        _required(forecast_id, reviewer, reason)
        with _open(self.path) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _check_history(db, forecast_id=forecast_id)
            events = {
                row[1]: _read(row)
                for row in db.execute(
                    "SELECT * FROM forecast_events WHERE forecast_id=?",
                    (forecast_id,),
                )
            }
            if "register" not in events:
                raise ValueError("unknown forecast")
            original = events["register"]
            payload = _withdrawal_payload(original, reviewer, reason)
            if "withdraw" in events:
                if events["withdraw"].payload != payload:
                    raise ValueError("withdrawal conflict")
                return events["withdraw"]
            now = _now()
            if now < original.recorded_at:
                raise ValueError("withdrawal predates registration")
            withdrawal = replace(
                original, kind="withdraw", recorded_at=now, payload=payload, sequence=None,
            )
            return _insert(db, withdrawal)
