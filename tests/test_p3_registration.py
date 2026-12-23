"""Test the journal with real files and independent connections, never live predictions."""

import json
import multiprocessing
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import FrozenInstanceError, asdict, replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Barrier, Event
from zoneinfo import ZoneInfo

import pytest

from quantos.decision import registration as reg
from quantos.learning import EvidenceRole, KnowledgeKind, SessionCloseHorizon


@pytest.fixture
def demo(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import probe_p3_registration

    return probe_p3_registration


@pytest.fixture
def journal(tmp_path):
    return reg.ForecastJournal.create(tmp_path / "forecast #1.sqlite")


@pytest.fixture
def args(demo):
    plan, item = demo.draft(), demo.candidate()
    return plan, item, demo.fixture_review(plan, item, demo.AT)


def test_workspace_rehearsal_and_original_kept(demo):
    report = demo.run()
    assert report["mode"] == "synthetic"
    assert report["verified_backup_events"] == 3
    assert [len(f["digests"]) for f in report["frames"]] == [1, 1, 1, 1, 1, 2, 3]
    first, second, cancelled = report["entries"]
    assert [e["sequence"] for e in report["entries"]] == [1, 2, 3]
    assert [f["sequence"] for f in report["frames"]] == [1, 1, None, None, None, 2, 3]
    assert first["payload"]["proposal"]["probability"] == 0.55
    assert first["payload"]["proposal"]["supersedes_digest"] is None
    assert second["payload"]["proposal"]["probability"] == 0.65
    assert second["payload"]["proposal"]["supersedes"] == first["id"]
    assert second["payload"]["proposal"]["supersedes_digest"] == first["digest"]
    assert cancelled["payload"]["original"] == second["digest"]


def _writer(path, inputs, barrier, results):
    barrier.wait(timeout=20)
    try:
        results.put(reg.ForecastJournal(path).register(*inputs).digest)
    except ValueError as exc:
        results.put(str(exc))


@pytest.mark.parametrize("mutation", ["same", "different-content", "different-id"])
def test_concurrent_processes_have_one_winner(journal, args, demo, mutation):
    plan, item, review = args
    if mutation == "different-id":
        plan = replace(plan, forecast_id="other")
    elif mutation == "different-content":
        plan = replace(plan, probability=0.25)
    competing = (plan, item, demo.fixture_review(plan, item, review.reviewed_at))
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    queue = ctx.Queue()
    jobs = [
        ctx.Process(target=_writer, args=(journal.path, a, barrier, queue))
        for a in [args, competing]
    ]
    try:
        for job in jobs:
            job.start()
        for job in jobs:
            job.join(timeout=25)
            assert job.exitcode == 0
        results = [queue.get(timeout=2) for _ in jobs]
    finally:
        for job in jobs:
            if job.is_alive():
                job.kill()
                job.join()
        queue.close()
    (winner,) = journal.entries("demo")
    if mutation == "same":
        assert results == [winner.digest, winner.digest]
    else:
        reason = (
            "forecast identifier conflict"
            if mutation == "different-content"
            else "stale predecessor or version conflict"
        )
        assert sorted(results) == sorted([winner.digest, reason])


def _crash(path, inputs, before):
    if before:
        insert = reg._insert

        def stop_after_sql(db, entry):
            insert(db, entry)
            os._exit(71)

        reg._insert = stop_after_sql
    reg.ForecastJournal(path).register(*inputs)
    os._exit(72)


@pytest.mark.parametrize("before", [True, False])
def test_abrupt_exit_either_side_of_commit(journal, args, before):
    child = multiprocessing.get_context("spawn").Process(
        target=_crash,
        args=(journal.path, args, before),
    )
    child.start()
    child.join(timeout=25)
    if child.is_alive():
        child.kill()
        child.join()
    assert child.exitcode == (71 if before else 72)
    recovered = reg.ForecastJournal(journal.path)
    old = recovered.entries("demo")
    assert len(old) == (0 if before else 1)
    entry = recovered.register(*args)
    assert entry.sequence == 1
    assert recovered.entries("demo") == (entry,)
    if old:
        assert entry == old[0]


def test_append_withdrawal_and_idempotent_retry(journal, args):
    original = journal.register(*args)
    receipt = journal.withdraw("f1", reviewer="fixture", reason="withdraw")
    assert journal.withdraw("f1", reviewer="fixture", reason="withdraw") == receipt
    assert journal.register(*args) == original
    assert json.loads(receipt.payload)["original"] == original.digest
    with pytest.raises(ValueError, match="withdrawal conflict"):
        journal.withdraw("f1", reviewer="fixture", reason="revision")
    with pytest.raises(ValueError, match="unknown"):
        journal.withdraw("missing", reviewer="fixture", reason="withdraw")
    assert journal.entries("demo") == (original, receipt)


def test_concurrent_equal_clock_receipts_arrive_in_reverse_append_order(
    journal, args, demo, monkeypatch, tmp_path,
):
    plan, item, _ = args
    other = replace(
        plan, forecast_id="g1", hypothesis=replace(plan.hypothesis, hypothesis_id="other"),
    )
    start, delivered = Barrier(2), Event()
    replies = []
    connect = reg._open

    @contextmanager
    def delay_first_response(path):
        with connect(path) as db:
            yield db
            # Hold the first response after SQLite has released the writer lock.
            assert not db.in_transaction
            if db.execute("SELECT last_insert_rowid()").fetchone() == (1,):
                assert delivered.wait(timeout=10)

    def write(draft):
        review = demo.fixture_review(draft, item, demo.AT)
        start.wait(timeout=10)
        replies.append(reg.ForecastJournal(journal.path).register(draft, item, review))
        delivered.set()

    with monkeypatch.context() as patch:
        patch.setattr(reg, "_now", lambda: demo.AT)
        patch.setattr(reg, "_open", delay_first_response)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(write, (plan, other)))
    later, earlier = replies
    assert earlier.recorded_at == later.recorded_at == demo.AT
    assert [entry.sequence for entry in replies] == [2, 1]
    with pytest.raises(FrozenInstanceError):
        earlier.sequence = 2
    saved = [(e.sequence, e.digest) for e in replies]
    backup = reg.ForecastJournal(tmp_path / "backup.sqlite")
    with closing(sqlite3.connect(journal.path)) as src, closing(sqlite3.connect(backup.path)) as dst:
        src.backup(dst)
    with pytest.raises(ValueError, match="receipt mismatch"):
        backup.verify_recovery(tuple(e.digest for e in replies))
    assert backup.verify_recovery(demo._ordered_receipts(saved, through=2)) == 2


def test_external_receipts_require_a_trusted_complete_sequence(journal, args, demo):
    first = journal.register(*args)
    last = journal.withdraw("f1", reviewer="fixture", reason="withdraw")
    a, b = (first.sequence, first.digest), (last.sequence, last.digest)
    assert demo._ordered_receipts((b, a, a), through=2) == (first.digest, last.digest)
    for invalid in (None, True, False, 0, -1, 1.0, "1"):
        with pytest.raises(ValueError, match="sequence"):
            demo._ordered_receipts(((invalid, first.digest), b), through=2)
        with pytest.raises(ValueError, match="sequence"):
            demo._ordered_receipts((a,), through=invalid)
    for invalid in ((a,), (b,), (a, (3, last.digest)), (a, (2, first.digest)), (a, (1, last.digest), b)):
        with pytest.raises(ValueError, match="sequence"):
            demo._ordered_receipts(invalid, through=2)
    # A fabricated but contiguous order still needs to match independent event digests.
    swapped = demo._ordered_receipts(((2, first.digest), (1, last.digest)), through=2)
    with pytest.raises(ValueError, match="receipt mismatch"):
        journal.verify_recovery(swapped)


def test_stored_sequence_must_be_a_positive_integer(journal, args):
    first = journal.register(*args)
    with closing(sqlite3.connect(journal.path)) as db:
        row = db.execute("SELECT * FROM forecast_events").fetchone()
        for invalid in (None, True, False, 0, -1, 1.0, "1"):
            with pytest.raises(ValueError, match="sequence"):
                reg._read((*row[:-1], invalid))
        db.execute("DROP TRIGGER prevent_event_change")
        db.execute("UPDATE forecast_events SET sequence = 0")
        db.commit()
    with pytest.raises(ValueError, match="sequence"):
        journal.entries("demo")
    with pytest.raises(ValueError, match="sequence"):
        journal.register(*args)
    with pytest.raises(ValueError, match="sequence"):
        journal.verify_recovery((first.digest,))


def test_only_a_successful_insert_can_issue_a_sequence(journal, args):
    with closing(sqlite3.connect(journal.path)) as db:
        db.execute(
            "CREATE TRIGGER skip BEFORE INSERT ON forecast_events BEGIN SELECT RAISE(IGNORE); END"
        )
        with pytest.raises(ValueError, match="assigned sequence"):
            journal.register(*args)
        assert journal.entries("demo") == ()
        db.execute("DROP TRIGGER skip")
    first = journal.register(*args)
    assert first.sequence == 1
    with reg._open(journal.path) as db, db:
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError, match="assigned on append"):
            reg._insert(db, replace(first, sequence=2))
    assert journal.entries("demo") == (first,)


@pytest.mark.parametrize(("version", "parent"), [(1, "f1"), (3, "f1"), (2, None), (2, "other")])
def test_predecessor_and_revision_must_match(journal, args, demo, version, parent):
    first = journal.register(*args)
    plan, item, _ = args
    new = replace(
        plan,
        forecast_id="other-forecast",
        supersedes=parent,
        supersedes_digest=first.digest if parent else None,
        hypothesis=replace(plan.hypothesis, version=version),
    )
    with pytest.raises(ValueError, match="version conflict"):
        journal.register(new, item, demo.fixture_review(new, item, first.recorded_at))
    assert journal.entries("demo") == (first,)


def test_new_revision_requires_the_reviewed_registration_digest(journal, args, demo, monkeypatch):
    monkeypatch.setattr(reg, "_now", lambda: demo.AT)
    plan, item, review = args
    first = journal.register(*args)
    revision = replace(
        plan, forecast_id="f2", supersedes="f1", hypothesis=replace(plan.hypothesis, version=2),
    )
    with pytest.raises(ValueError, match="predecessor digest"):
        revision.fingerprint(item)
    # A caller can supply a receipt directly without using fingerprint().
    digest = reg._digest(reg._encode(revision._proposal(item)))
    with pytest.raises(ValueError, match="predecessor digest"):
        journal.register(revision, item, replace(review, proposal_sha256=digest))
    assert journal.entries("demo") == (first,)


def test_revision_review_cannot_move_between_same_id_histories(
    journal, args, demo, tmp_path, monkeypatch,
):
    monkeypatch.setattr(reg, "_now", lambda: demo.AT)
    plan, item, _ = args
    first = journal.register(*args)
    other = reg.ForecastJournal.create(tmp_path / "other.sqlite")
    changed = replace(plan, probability=0.65)
    foreign = other.register(changed, item, demo.fixture_review(changed, item, demo.AT))
    assert foreign.forecast_id == first.forecast_id and foreign.digest != first.digest
    revision = replace(
        plan, forecast_id="f2", supersedes=foreign.forecast_id, supersedes_digest=foreign.digest,
        probability=0.75, hypothesis=replace(plan.hypothesis, version=2),
    )
    approval = demo.fixture_review(revision, item, demo.AT)
    foreign_revision = other.register(revision, item, approval)
    with pytest.raises(ValueError, match="predecessor digest"):
        journal.register(revision, item, approval)
    rebound = replace(revision, supersedes_digest=first.digest)
    with pytest.raises(ValueError, match="approved review"):
        journal.register(rebound, item, approval)
    assert journal.entries("demo") == (first,)
    reviewed = demo.fixture_review(rebound, item, demo.AT)
    second = journal.register(rebound, item, reviewed)
    assert second.digest != foreign_revision.digest
    assert journal.register(rebound, item, reviewed) == second
    assert journal.entries("demo") == (first, second)


def test_legacy_approval_only_retries_the_original_event(journal, args, demo, monkeypatch):
    monkeypatch.setattr(reg, "_now", lambda: demo.AT)
    plan, item, review = args
    revision = replace(
        plan, forecast_id="f2", supersedes="f1", hypothesis=replace(plan.hypothesis, version=2),
    )
    originals = []
    for request in (plan, revision):
        # Simulate a pre-upgrade registration with no digest field in its reviewed proposal.
        proposal = request._proposal(item)
        del proposal["supersedes_digest"]
        old_review = replace(review, proposal_sha256=reg._digest(reg._encode(proposal)))
        with pytest.raises(ValueError, match="legacy review"):
            journal.register(request, item, old_review)
        assert journal.entries("demo") == tuple(originals)
        event = reg.JournalEntry(
            request.forecast_id, "register", "demo", request.hypothesis.version, demo.AT,
            demo.AT + timedelta(hours=1),
            reg._encode({"proposal": proposal, "review": asdict(old_review)}),
        )
        assert event.sequence is None
        # The old seven-field representation must remain byte-for-byte verifiable.
        original = asdict(event)
        del original["sequence"]
        expected_digest = reg._digest(reg._encode(original))
        with reg._open(journal.path) as db, db:
            db.execute("BEGIN IMMEDIATE")
            saved = reg._insert(db, event)
        before = journal.path.read_bytes()
        retry = journal.register(request, item, old_review)
        assert retry == saved == event
        assert retry.sequence == saved.sequence == len(originals) + 1
        assert retry.digest == event.digest == expected_digest
        assert journal.path.read_bytes() == before
        with pytest.raises(ValueError, match="approved review"):
            journal.register(replace(request, probability=0.65), item, old_review)
        originals.append(saved)
    previous = originals[-1]
    next_plan = replace(
        plan, forecast_id="f3", supersedes=previous.forecast_id, supersedes_digest=previous.digest,
        hypothesis=replace(plan.hypothesis, version=3),
    )
    third = journal.register(next_plan, item, demo.fixture_review(next_plan, item, demo.AT))
    assert journal.register(revision, item, old_review) == previous
    assert journal.entries("demo") == (*originals, third)
    assert journal.verify_recovery(tuple(e.digest for e in (*originals, third))) == 3


@pytest.mark.parametrize(
    "field",
    [
        "probability",
        "benchmark",
        "event_definition",
        "input_version",
        "model_version",
        "rule_version",
        "prompt_version",
        "horizon_seconds",
        "risk",
    ],
)
def test_review_cannot_be_reused_after_edit(args, journal, field):
    plan, item, review = args
    if field == "risk":
        item = replace(item, risk=replace(item.risk, overall_score=0.3))
    elif field in ("benchmark", "horizon_seconds"):
        value = "new" if field == "benchmark" else 12
        plan = replace(plan, hypothesis=replace(plan.hypothesis, **{field: value}))
    else:
        plan = replace(plan, **{field: 0.5 if field == "probability" else "new"})
    with pytest.raises(ValueError, match="approved review"):
        journal.register(plan, item, review)
    assert not journal.entries("demo")


def test_blocked_missing_ambiguous_and_tampered_inputs_fail_closed(journal, args, demo):
    plan, item, review = args
    (ev,) = item.evidence
    for key in ("version_id", "canonical_uri", "source_family", "first_seen_at", "recorded_at"):
        bad = replace(ev, metadata=ev.metadata | {key: "changed"})
        with pytest.raises(ValueError, match="provenance"):
            journal.register(plan, replace(item, evidence=(bad,)), review)
    for other in [
        demo.candidate(missing=True),
        demo.candidate(veto=True),
        replace(item, evidence=()),
        replace(item, evidence=(ev, ev)),
    ]:
        with pytest.raises(ValueError, match="blocked|ambiguous"):
            journal.register(plan, other, review)
    for decision in [None, replace(review, approved=False), replace(review, approved=1)]:
        with pytest.raises(ValueError, match="approved review"):
            journal.register(plan, item, decision)
    assert not journal.entries("demo")


@pytest.mark.parametrize("declared", [None, "", "unknown", "INTERPRETATION"])
def test_invalid_or_conflicting_declaration_is_not_a_legacy_observation(args, declared):
    plan, candidate, _ = args
    (source,) = candidate.evidence
    changed = replace(source, metadata=source.metadata | {"kind": declared})
    with pytest.raises(ValueError, match="citation provenance"):
        plan.fingerprint(replace(candidate, evidence=(changed,)))


def test_statistical_association_keeps_its_kind_when_used_as_counterevidence(journal, args, demo):
    plan, candidate, _ = args
    (source,) = candidate.evidence
    summary = "Synthetic association between two series."
    link = replace(
        demo.LINK, evidence_id="association", content_sha256=sha256(summary.encode()).hexdigest(),
        kind=KnowledgeKind.STATISTICAL_ASSOCIATION, role=EvidenceRole.CONTRADICTS,
    )
    metadata = source.metadata | {
        "evidence_id": link.evidence_id, "version_id": link.content_sha256,
        "kind": "STATISTICAL_ASSOCIATION", "role": "CONTEXT",
    }
    row = replace(source, summary=summary, metadata=metadata)
    candidate = replace(candidate, evidence=(row,))
    plan = replace(plan, hypothesis=replace(plan.hypothesis, evidence=(link,)))
    receipt = journal.register(plan, candidate, demo.fixture_review(plan, candidate, demo.AT))
    (entry,) = reg.ForecastJournal(journal.path).entries(plan.hypothesis.hypothesis_id)
    assert entry.digest == receipt.digest
    (citation,) = json.loads(entry.payload)["proposal"]["hypothesis"]["evidence"]
    assert citation["kind"] == "STATISTICAL_ASSOCIATION"
    assert citation["role"] == "CONTRADICTS"


def test_future_review_and_late_evidence_are_not_backdated(journal, args, demo, monkeypatch):
    plan, item, review = args
    later = demo.AT + timedelta(microseconds=1)
    monkeypatch.setattr(reg, "_now", lambda: demo.AT)
    with pytest.raises(ValueError, match="future"):
        journal.register(plan, item, replace(review, reviewed_at=later))
    link = replace(demo.LINK, recorded_at=later)
    h = replace(plan.hypothesis, registered_at=later, evidence=(link,))
    with pytest.raises(ValueError, match="provenance"):
        journal.register(replace(plan, hypothesis=h), item, review)
    with pytest.raises(ValueError, match="timezone-aware"):
        replace(review, reviewed_at=later.replace(tzinfo=None))
    assert not journal.entries("demo")


@pytest.mark.parametrize(
    "at",
    [
        datetime(2026, 3, 8, 6, 30, tzinfo=UTC),
        datetime(2026, 11, 1, 5, 30, tzinfo=UTC),
        datetime(2026, 1, 1, 23, 30, tzinfo=UTC),
    ],
)
def test_actual_clock_frozen_on_first_success(journal, args, at, monkeypatch):
    plan, item, decision = args
    review = replace(decision, reviewed_at=at.astimezone(ZoneInfo("America/New_York")))
    monkeypatch.setattr(reg, "_now", lambda: at)
    logged = journal.register(plan, item, review)
    assert logged.recorded_at == at
    assert logged.target_end == at + timedelta(hours=1)
    monkeypatch.setattr(reg, "_now", lambda: at + timedelta(days=1))
    assert journal.register(plan, item, review) == logged
    withdrawn = journal.withdraw(plan.forecast_id, reviewer="fixture", reason="withdraw")
    assert withdrawn.target_end == logged.target_end < withdrawn.recorded_at
    assert journal.verify_recovery((logged.digest, withdrawn.digest)) == 2


def test_session_target_is_frozen_at_write(journal, demo, args, monkeypatch):
    plan, item, _ = args
    rule = SessionCloseHorizon.from_calendar(
        "XNYS",
        1,
        start=date(2026, 1, 1),
        end=date(2026, 12, 31),
    )
    plan = replace(
        plan, hypothesis=replace(plan.hypothesis, horizon_seconds=None, session_horizon=rule)
    )
    at = datetime(2026, 11, 25, 21, tzinfo=UTC)
    monkeypatch.setattr(reg, "_now", lambda: at)
    decision = demo.fixture_review(plan, item, at)
    entry = journal.register(plan, item, decision)
    assert entry.target_end == datetime(2026, 11, 27, 18, tzinfo=UTC)

    def no_calendar(*args):
        pytest.fail("recovery must not resolve an already frozen close again")

    monkeypatch.setattr(SessionCloseHorizon, "target_after", no_calendar)
    assert journal.entries("demo") == (entry,)
    assert journal.verify_recovery((entry.digest,)) == 1
    assert journal.register(plan, item, decision) == entry


def test_missing_file_and_mutation_do_not_silently_rewrite(journal, args):
    logged = journal.register(*args)
    with pytest.raises(FileExistsError):
        reg.ForecastJournal.create(journal.path)
    with closing(sqlite3.connect(journal.path)) as db:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("UPDATE forecast_events SET payload = '{}'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("DELETE FROM forecast_events")
        db.rollback()
        assert journal.entries("demo") == (logged,)
        db.execute("DROP TRIGGER prevent_event_change")
        db.execute("UPDATE forecast_events SET payload = '{}'")
        db.commit()
    with pytest.raises(ValueError, match="digest mismatch"):
        journal.entries("demo")
    journal.path.unlink()
    with pytest.raises(sqlite3.OperationalError):
        journal.register(*args)
    assert not journal.path.exists()


def test_registration_rejects_old_revision_review_and_backward_clock(
    demo, journal, args, monkeypatch
):
    plan, item, _ = args
    now = demo.AT + timedelta(days=1)
    monkeypatch.setattr(reg, "_now", lambda: now)
    original = journal.register(*args)
    updated = replace(
        plan,
        forecast_id="next",
        supersedes=plan.forecast_id,
        supersedes_digest=original.digest,
        hypothesis=replace(plan.hypothesis, version=2),
    )
    with pytest.raises(ValueError, match="stale review"):
        journal.register(updated, item, demo.fixture_review(updated, item, demo.AT))
    monkeypatch.setattr(reg, "_now", lambda: demo.AT)
    with pytest.raises(ValueError, match="predates"):
        journal.withdraw("f1", reviewer="fixture", reason="withdraw")
    independent = replace(
        plan, forecast_id="another", hypothesis=replace(plan.hypothesis, hypothesis_id="other")
    )
    with pytest.raises(ValueError, match="clock moved backwards"):
        journal.register(independent, item, demo.fixture_review(independent, item, demo.AT))
    assert journal.entries("demo") == (original,)
    assert not journal.entries("other")


def test_sqlite_backup_restores_only_committed_chain(journal, args, demo, monkeypatch, tmp_path):
    """A backup made inside an in-flight write must not expose that pending event."""
    plan, item, _ = args
    monkeypatch.setattr(reg, "_now", lambda: demo.AT)
    first = journal.register(*args)
    withdrawn = journal.withdraw(first.forecast_id, reviewer="fixture", reason="withdraw")
    revised = replace(
        plan,
        forecast_id="backup-next",
        supersedes=first.forecast_id,
        supersedes_digest=first.digest,
        hypothesis=replace(plan.hypothesis, version=2),
    )
    revised_at = demo.AT + timedelta(seconds=1)
    decision = demo.fixture_review(revised, item, revised_at)
    monkeypatch.setattr(reg, "_now", lambda: revised_at)
    backup_path = tmp_path / "backup.sqlite"
    insert = reg._insert

    def backup_before_commit(db, entry):
        result = insert(db, entry)
        assert db.in_transaction
        assert db.execute("SELECT COUNT(*) FROM forecast_events").fetchone() == (3,)
        with (
            closing(sqlite3.connect(journal.path.as_uri() + "?mode=ro", uri=True)) as source,
            closing(sqlite3.connect(backup_path)) as destination,
        ):
            source.backup(destination)
        return result

    monkeypatch.setattr(reg, "_insert", backup_before_commit)
    second = journal.register(revised, item, decision)
    monkeypatch.setattr(reg, "_insert", insert)

    restored = reg.ForecastJournal(backup_path)
    assert journal.entries("demo") == (first, withdrawn, second)
    assert restored.entries("demo") == (first, withdrawn)
    with closing(sqlite3.connect(backup_path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("DELETE FROM forecast_events")
        db.rollback()
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("UPDATE forecast_events SET payload = '{}'")
        db.rollback()
    assert restored.register(*args) == first
    assert restored.withdraw(first.forecast_id, reviewer="fixture", reason="withdraw") == withdrawn
    assert restored.register(revised, item, decision) == second
    assert restored.entries("demo") == journal.entries("demo")
    receipt = restored.withdraw(second.forecast_id, reviewer="fixture", reason="restore-only")
    assert reg.ForecastJournal(backup_path).entries("demo") == (first, withdrawn, second, receipt)
    assert journal.entries("demo") == (first, withdrawn, second)


@pytest.mark.parametrize("kind", ["register", "withdraw"])
@pytest.mark.parametrize("collision", ["forecast", "version", "sequence"])
def test_independent_import_cannot_replace_valid_history(
    journal, args, demo, tmp_path, kind, collision
):
    """Even a row with a valid digest from a separate rehearsal must not replace history."""
    plan, item, _ = args
    original = journal.register(*args)
    withdrawal = journal.withdraw(original.forecast_id, reviewer="fixture", reason="original")
    donor = reg.ForecastJournal.create(tmp_path / "other.sqlite")
    changed = replace(
        plan,
        forecast_id=plan.forecast_id if collision == "forecast" else "other-id",
        hypothesis=replace(
            plan.hypothesis, hypothesis_id="demo" if collision == "version" else "other"
        ),
        probability=0.65,
    )
    donor.register(changed, item, demo.fixture_review(changed, item, demo.AT))
    donor.withdraw(changed.forecast_id, reviewer="fixture", reason="different")
    with closing(sqlite3.connect(donor.path)) as db:
        row = db.execute("SELECT * FROM forecast_events WHERE kind=?", (kind,)).fetchone()
    # Isolate the natural keys from the explicit primary key.
    if collision != "sequence":
        row = (*row[:-1], None)
    with closing(sqlite3.connect(journal.path)) as db:
        db.execute("PRAGMA recursive_triggers=OFF")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("INSERT OR REPLACE INTO forecast_events VALUES (?,?,?,?,?,?,?,?,?)", row)
        db.commit()
    reopened = reg.ForecastJournal(journal.path)
    assert reopened.entries("demo") == (original, withdrawal)
    assert not reopened.entries("other")
    assert reopened.register(*args) == original
    assert reopened.withdraw(original.forecast_id, reviewer="fixture", reason="original") == withdrawal


def test_legacy_guard_install_is_atomic_and_survives_backup(journal, args, tmp_path, monkeypatch):
    original = journal.register(*args)
    with closing(sqlite3.connect(journal.path)) as db:
        db.execute("DROP TRIGGER prevent_event_replace")
        db.commit()

    def guard_present():
        with closing(sqlite3.connect(journal.path)) as db:
            return db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='prevent_event_replace'"
            ).fetchone() is not None

    assert journal.entries("demo") == (original,)
    assert journal.register(*args) == original
    assert not guard_present()
    insert = reg._insert

    def interrupt(db, entry):
        insert(db, entry)
        raise RuntimeError("interrupted")

    withdrawal = {"reviewer": "fixture", "reason": "withdraw"}
    with monkeypatch.context() as patch:
        patch.setattr(reg, "_insert", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            journal.withdraw(original.forecast_id, **withdrawal)
    assert not guard_present()
    assert journal.entries("demo") == (original,)

    withdrawn = journal.withdraw(original.forecast_id, **withdrawal)
    assert guard_present()
    restored = reg.ForecastJournal(tmp_path / "restored.sqlite")
    with (
        closing(sqlite3.connect(journal.path)) as source,
        closing(sqlite3.connect(restored.path)) as db,
    ):
        source.backup(db)
        db.execute("PRAGMA recursive_triggers=OFF")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute(
                "REPLACE INTO forecast_events SELECT * FROM forecast_events WHERE kind='withdraw'"
            )
        db.commit()
    assert restored.entries("demo") == journal.entries("demo") == (original, withdrawn)


def _import_damaged_event(path, event, *, reversed_order):
    with closing(sqlite3.connect(path)) as db:
        if reversed_order:
            # Both positions must be valid to isolate the broken order of the link.
            db.execute("DROP TRIGGER prevent_event_change")
            db.execute("UPDATE forecast_events SET sequence = 2")
            db.executescript(reg._SCHEMA)
        sequence = 1 if reversed_order else 2
        db.execute(
            "INSERT INTO forecast_events VALUES (?,?,?,?,?,?,?,?,?)",
            (event.forecast_id, event.kind, event.hypothesis_id, event.version,
             event.recorded_at.isoformat(), event.target_end.isoformat(), event.payload,
             event.digest, sequence),
        )
        db.commit()
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        rows = db.execute("SELECT * FROM forecast_events ORDER BY sequence").fetchall()
        assert (event, sequence) in [(reg._read(row), row[-1]) for row in rows]
        return rows


@pytest.mark.parametrize("damage", [
    "foreign", "orphan", "wrong-hypothesis", "wrong-version", "wrong-target",
    "earlier-time", "earlier-sequence", "empty-reason", "bad-json",
])
def test_recovery_rejects_unlinked_withdrawal(
    journal, args, demo, tmp_path, monkeypatch, damage,
):
    """A valid row digest alone cannot authorize cancelling a different registration."""
    plan, item, review = args
    monkeypatch.setattr(reg, "_now", lambda: demo.AT)
    if damage != "orphan":
        original = journal.register(*args)

    donor = reg.ForecastJournal.create(tmp_path / "donor.sqlite")
    other = replace(plan, probability=0.65) if damage == "foreign" else plan
    source = donor.register(other, item, demo.fixture_review(other, item, demo.AT))
    withdrawal = donor.withdraw(source.forecast_id, reviewer="fixture", reason="cancel")
    if damage == "foreign":
        assert source.digest != original.digest
        assert source.target_end == original.target_end
    elif damage != "orphan":
        assert source == original
    changes = {
        "wrong-hypothesis": {"hypothesis_id": "unrelated"},
        "wrong-version": {"version": 2},
        "empty-reason": {"payload": withdrawal.payload.replace('"cancel"', '""')},
        "bad-json": {"payload": "invalid"},
        "wrong-target": {"target_end": source.target_end + timedelta(seconds=1)},
        "earlier-time": {"recorded_at": demo.AT - timedelta(microseconds=1)},
    }
    event = replace(withdrawal, **changes.get(damage, {}))
    before = _import_damaged_event(journal.path, event, reversed_order=damage == "earlier-sequence")

    recovered = reg.ForecastJournal(journal.path)
    with pytest.raises(ValueError, match="withdrawal link"):
        recovered.entries("demo")
    if damage == "foreign":
        # A mixed receipt set that matches the rows must still fail the link check.
        with pytest.raises(ValueError, match="withdrawal link"):
            recovered.verify_recovery((original.digest, event.digest))
    if damage == "wrong-hypothesis":
        with pytest.raises(ValueError, match="withdrawal link"):
            recovered.entries("unrelated")
    with pytest.raises(ValueError, match="withdrawal link"):
        recovered.register(plan, item, review)
    with pytest.raises(ValueError, match="withdrawal link"):
        recovered.withdraw(plan.forecast_id, reviewer="fixture", reason="cancel")
    if damage != "orphan":
        next_plan = replace(
            plan, forecast_id="f2", supersedes=plan.forecast_id,
            supersedes_digest=original.digest,
            hypothesis=replace(plan.hypothesis, version=2),
        )
        with pytest.raises(ValueError, match="withdrawal link"):
            recovered.register(next_plan, item, demo.fixture_review(next_plan, item, demo.AT))
    with closing(sqlite3.connect(journal.path)) as db:
        assert db.execute("SELECT * FROM forecast_events ORDER BY sequence").fetchall() == before

    # Unrelated history is still usable. Restore does not silently delete bad events.
    independent = replace(
        plan, forecast_id="clean", hypothesis=replace(plan.hypothesis, hypothesis_id="clean")
    )
    clean = recovered.register(independent, item, demo.fixture_review(independent, item, demo.AT))
    closed = recovered.withdraw("clean", reviewer="fixture", reason="cancel")
    assert recovered.entries("clean") == (clean, closed)
    with pytest.raises(ValueError, match="withdrawal link"):
        recovered.entries("demo")


@pytest.mark.parametrize("damage", [
    "orphan", "different-parent", "stale-review", "reversed", "gap",
    "wrong-id", "wrong-version", "unapproved", "future-review", "changed-proposal", "bad-json",
    "same-id-different-content", "legacy-downgrade", "null-predecessor",
    "shifted-target", "nonfuture-session",
])
def test_recovery_blocks_broken_registration_chain(
    journal, args, demo, tmp_path, monkeypatch, damage,
):
    """A complete SQLite row from another rehearsal may not belong to this history."""
    plan, item, review = args
    now = demo.AT
    monkeypatch.setattr(reg, "_now", lambda: now)
    donor = reg.ForecastJournal.create(tmp_path / "donor.sqlite")
    parent = replace(plan, forecast_id="other") if damage == "different-parent" else plan
    if damage == "same-id-different-content":
        parent = replace(plan, probability=0.65)
    prior = donor.register(parent, item, demo.fixture_review(parent, item, now))
    revision = replace(
        plan, forecast_id="f2", supersedes=parent.forecast_id, supersedes_digest=prior.digest,
        hypothesis=replace(plan.hypothesis, version=2),
    )
    if damage == "nonfuture-session":
        rule = SessionCloseHorizon.from_calendar(
            "XNYS", 1, start=date(2019, 12, 1), end=date(2020, 1, 31),
        )
        spec = replace(revision.hypothesis, horizon_seconds=None, session_horizon=rule)
        revision = replace(revision, hypothesis=spec)
    approval = demo.fixture_review(revision, item, now)
    now += timedelta(seconds=2)
    second = donor.register(revision, item, approval)
    third = replace(
        plan, forecast_id="f3", supersedes="f2", supersedes_digest=second.digest,
        hypothesis=replace(plan.hypothesis, version=3),
    )
    if damage == "gap":
        event = donor.register(third, item, demo.fixture_review(third, item, now))
    else:
        event = second

    now = demo.AT + timedelta(seconds=int(damage == "stale-review"))
    if damage != "orphan":
        first = journal.register(*args)
    now += timedelta(seconds=5)
    if damage == "wrong-id":
        event = replace(event, forecast_id="unexpected")
    elif damage == "shifted-target":
        event = replace(event, target_end=event.target_end - timedelta(microseconds=1))
    elif damage == "nonfuture-session":
        event = replace(event, target_end=event.recorded_at)
    elif damage == "wrong-version":
        event = replace(event, version=3)
    elif damage == "bad-json":
        event = replace(event, payload="{")
    elif damage in {"legacy-downgrade", "null-predecessor", "different-parent", "stale-review"}:
        payload = json.loads(event.payload)
        proposal = payload["proposal"]
        if damage == "legacy-downgrade":
            del proposal["supersedes_digest"]
        elif damage == "null-predecessor":
            proposal["supersedes_digest"] = None
        else:
            # Isolate the ID or review time violation even when the digest matches.
            proposal["supersedes_digest"] = first.digest
        payload["review"]["proposal_sha256"] = reg._digest(reg._encode(proposal))
        event = replace(event, payload=reg._encode(payload))
    elif damage in {"unapproved", "future-review", "changed-proposal"}:
        payload = json.loads(event.payload)
        if damage == "unapproved":
            payload["review"]["approved"] = False
        elif damage == "future-review":
            payload["review"]["reviewed_at"] = now.isoformat()
        else:
            payload["proposal"]["probability"] = 0.6
        event = replace(event, payload=reg._encode(payload))

    before = _import_damaged_event(journal.path, event, reversed_order=damage == "reversed")

    recovered = reg.ForecastJournal(journal.path)
    with pytest.raises(ValueError, match="registration chain"):
        recovered.entries("demo")
    if damage in {"shifted-target", "nonfuture-session"}:
        # The original receipt already detects an import with a recomputed row digest.
        assert event.payload == second.payload and event.digest != second.digest
        with pytest.raises(ValueError, match="receipt mismatch"):
            recovered.verify_recovery((first.digest, second.digest))
        with pytest.raises(ValueError, match="registration chain"):
            recovered.register(revision, item, approval)
    if damage in {
        "same-id-different-content", "legacy-downgrade", "null-predecessor",
        "shifted-target", "nonfuture-session",
    }:
        with pytest.raises(ValueError, match="registration chain"):
            recovered.verify_recovery((first.digest, event.digest))
    with pytest.raises(ValueError, match="registration chain"):
        recovered.register(plan, item, review)
    with pytest.raises(ValueError, match="registration chain"):
        recovered.withdraw(event.forecast_id, reviewer="fixture", reason="cancel")
    next_plan = replace(
        plan, forecast_id="next", supersedes=event.forecast_id,
        supersedes_digest=event.digest,
        hypothesis=replace(plan.hypothesis, version=event.version + 1),
    )
    with pytest.raises(ValueError, match="registration chain"):
        recovered.register(next_plan, item, demo.fixture_review(next_plan, item, now))
    with closing(sqlite3.connect(journal.path)) as db:
        assert db.execute("SELECT * FROM forecast_events ORDER BY sequence").fetchall() == before

    clean = replace(
        plan, forecast_id="clean", hypothesis=replace(plan.hypothesis, hypothesis_id="clean"),
    )
    receipt = recovered.register(clean, item, demo.fixture_review(clean, item, now))
    assert recovered.entries("clean") == (receipt,)


def test_interleaved_revisions_with_equal_clocks_survive_backup(
    journal, args, demo, tmp_path, monkeypatch,
):
    plan, item, _ = args
    monkeypatch.setattr(reg, "_now", lambda: demo.AT)

    def register(draft):
        return journal.register(draft, item, demo.fixture_review(draft, item, demo.AT))

    first = register(plan)
    other = register(replace(
        plan, forecast_id="g1", hypothesis=replace(plan.hypothesis, hypothesis_id="other"),
    ))
    second = register(replace(
        plan, forecast_id="f2", supersedes="f1", supersedes_digest=first.digest,
        hypothesis=replace(plan.hypothesis, version=2),
    ))
    cancelled = journal.withdraw("f1", reviewer="fixture", reason="withdraw old version")
    restored = reg.ForecastJournal(tmp_path / "restored.sqlite")
    with (
        closing(sqlite3.connect(journal.path)) as source,
        closing(sqlite3.connect(restored.path)) as backup,
    ):
        source.backup(backup)
    assert restored.entries("demo") == (first, second, cancelled)
    assert restored.entries("other") == (other,)
    assert [e.sequence for e in restored.entries("demo")] == [1, 3, 4]
    assert restored.entries("other")[0].sequence == 2
    assert [e.sequence for e in (first, other, second, cancelled)] == [1, 2, 3, 4]
    receipts = (first.digest, other.digest, second.digest, cancelled.digest)
    assert restored.verify_recovery(receipts) == 4
    with pytest.raises(ValueError, match="receipt mismatch"):
        restored.verify_recovery((other.digest, first.digest, *receipts[2:]))
    retry = restored.register(*args)
    assert retry == first and retry.sequence == 1
    assert restored.withdraw("f1", reviewer="fixture", reason="withdraw old version").sequence == 4


def test_recovery_requires_the_withdrawal_even_when_a_stale_backup_is_valid(
    journal, args, tmp_path,
):
    first = journal.register(*args)
    stale = reg.ForecastJournal(tmp_path / "stale #1.sqlite")
    with (
        closing(sqlite3.connect(journal.path)) as source,
        closing(sqlite3.connect(stale.path)) as backup,
    ):
        source.backup(backup)
        assert backup.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    cancelled = journal.withdraw(first.forecast_id, reviewer="fixture", reason="cancel")
    expected = (first.digest, cancelled.digest)
    assert stale.entries("demo") == (first,)
    before = stale.path.read_bytes()
    with pytest.raises(ValueError, match="receipt count"):
        stale.verify_recovery(expected)
    assert stale.path.read_bytes() == before
    assert journal.verify_recovery(expected) == 2
    with pytest.raises(ValueError, match="receipt count"):
        journal.verify_recovery((first.digest,))


def test_recovery_rejects_other_valid_content_for_the_same_id(
    journal, args, demo, tmp_path, monkeypatch,
):
    monkeypatch.setattr(reg, "_now", lambda: demo.AT)
    first = journal.register(*args)
    other = reg.ForecastJournal.create(tmp_path / "other.sqlite")
    plan, item, _ = args
    changed = replace(plan, probability=0.65)
    foreign = other.register(changed, item, demo.fixture_review(changed, item, demo.AT))
    assert other.entries("demo") == (foreign,)
    assert first.forecast_id == foreign.forecast_id and first.recorded_at == foreign.recorded_at
    with pytest.raises(ValueError, match="receipt mismatch"):
        other.verify_recovery((first.digest,))


@pytest.mark.parametrize("imported", ["withdrawal", "revision", "unrelated"])
def test_recovery_rejects_mixed_receipts_with_a_backward_clock(
    journal, args, demo, tmp_path, monkeypatch, imported,
):
    """Each database and receipt is valid alone. No timestamp or digest is edited."""
    plan, item, _ = args
    now = datetime(2026, 11, 1, 5, 59, 59, 999999, tzinfo=UTC)
    monkeypatch.setattr(reg, "_now", lambda: now)

    def register(db, draft):
        at = now.astimezone(ZoneInfo("America/New_York"))
        return db.register(draft, item, demo.fixture_review(draft, item, at))

    def withdraw(db):
        return db.withdraw("f1", reviewer="fixture", reason="withdraw")

    donor = reg.ForecastJournal.create(tmp_path / "donor.sqlite")
    first = journal.register(*args)
    assert donor.register(*args) == first
    revision = replace(
        plan, forecast_id="f2", supersedes="f1", supersedes_digest=first.digest,
        hypothesis=replace(plan.hypothesis, version=2),
    )
    skipped = register(donor, replace(
        plan, forecast_id="g1", hypothesis=replace(plan.hypothesis, hypothesis_id="other"),
    ))
    if imported == "withdrawal":
        early = withdraw(donor)
    elif imported == "revision":
        early = register(donor, revision)
    else:
        early = register(donor, replace(
            plan, forecast_id="h1", hypothesis=replace(plan.hypothesis, hypothesis_id="third"),
        ))
    now += timedelta(microseconds=1)  # New York's repeated hour, later in UTC.
    late = withdraw(journal) if imported == "revision" else register(journal, revision)
    assert donor.verify_recovery((first.digest, skipped.digest, early.digest)) == 3
    assert journal.verify_recovery((first.digest, late.digest)) == 2
    assert (first.sequence, late.sequence, early.sequence) == (1, 2, 3)
    assert early.recorded_at + timedelta(microseconds=1) == late.recorded_at
    with closing(sqlite3.connect(journal.path)) as db:
        db.execute("ATTACH DATABASE ? AS donor", (str(donor.path),))
        db.execute(
            "INSERT INTO main.forecast_events SELECT * FROM donor.forecast_events WHERE sequence=3"
        )
        db.commit()
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]

    restored = reg.ForecastJournal(journal.path)
    before = restored.path.read_bytes()
    with pytest.raises(ValueError, match="clock moved backwards"):
        restored.verify_recovery((first.digest, late.digest, early.digest))
    if imported == "unrelated":
        assert restored.entries("demo") == (first, late)
        assert restored.entries("third") == (early,)
    else:
        with pytest.raises(ValueError, match="clock moved backwards"):
            restored.entries("demo")
        with pytest.raises(ValueError, match="clock moved backwards"):
            restored.register(*args)
        with pytest.raises(ValueError, match="clock moved backwards"):
            withdraw(restored)
    assert restored.path.read_bytes() == before


def test_recovery_checks_sequence_and_recomputes_payload_digest(journal, args):
    first = journal.register(*args)
    with closing(sqlite3.connect(journal.path)) as db:
        db.execute("DROP TRIGGER prevent_event_change")
        db.execute("UPDATE forecast_events SET sequence = 2")
        db.commit()
        with pytest.raises(ValueError, match="sequence"):
            journal.verify_recovery((first.digest,))
        db.execute("UPDATE forecast_events SET sequence = 1, payload = '{}'")
        db.commit()
    with pytest.raises(ValueError, match="digest mismatch"):
        journal.verify_recovery((first.digest,))


def test_recovery_needs_independent_receipts_and_an_existing_file(journal, tmp_path):
    with pytest.raises(ValueError, match="receipts"):
        journal.verify_recovery(())
    missing = reg.ForecastJournal(tmp_path / "missing.sqlite")
    with pytest.raises(sqlite3.OperationalError):
        missing.verify_recovery(("a" * 64,))
    assert not missing.path.exists()


def test_recovery_uses_one_snapshot_across_concurrent_commit(journal, args, monkeypatch):
    with closing(sqlite3.connect(journal.path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    first = journal.register(*args)
    check = reg._check_history
    committed = []

    def check_snapshot(db, **kwargs):
        # Commit on a separate connection between receipt and history checks.
        patch.setattr(reg, "_check_history", check)
        committed.append(journal.withdraw(first.forecast_id, reviewer="fixture", reason="cancel"))
        assert db.execute("SELECT count(*) FROM forecast_events").fetchone() == (1,)
        check(db, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(reg, "_check_history", check_snapshot)
        assert journal.verify_recovery((first.digest,)) == 1
    with pytest.raises(ValueError, match="receipt count"):
        journal.verify_recovery((first.digest,))
    assert journal.verify_recovery((first.digest, committed[0].digest)) == 2


@pytest.mark.parametrize("difference", [-1, 0, 1])
def test_reviewed_registration_window_checks_transaction_time(
    journal, args, demo, monkeypatch, difference,
):
    eastern = ZoneInfo("America/New_York")
    first = datetime(2026, 11, 1, 1, 10, tzinfo=eastern, fold=0)
    deadline = first.replace(fold=1)
    limit = deadline.astimezone(UTC)
    now = first.astimezone(UTC)
    plan, item, _ = args
    plan = replace(
        plan, register_before=deadline,
        hypothesis=replace(plan.hypothesis, registered_at=first),
    )
    assert plan.register_before == limit
    assert plan.fingerprint(item) == replace(plan, register_before=limit).fingerprint(item)
    review = demo.fixture_review(plan, item, first)
    # Hold an actual SQLite write lock across the registration deadline.
    original_open = reg._open
    waiting = Event()

    @contextmanager
    def observe_lock(*a, **kw):
        with original_open(*a, **kw) as db:
            def trace(statement):
                if statement == "BEGIN IMMEDIATE":
                    waiting.set()

            db.set_trace_callback(trace)
            yield db

    monkeypatch.setattr(reg, "_now", lambda: now)
    with monkeypatch.context() as patch, ThreadPoolExecutor(1) as worker:
        patch.setattr(reg, "_open", observe_lock)
        with closing(sqlite3.connect(journal.path)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            result = worker.submit(journal.register, plan, item, review)
            assert waiting.wait(timeout=5) and not result.done()
            now = limit + timedelta(microseconds=difference)
            blocker.rollback()
        if difference >= 0:
            with pytest.raises(ValueError, match="expired"):
                result.result(timeout=5)
            assert not journal.entries("demo")
            return
        first_entry = result.result(timeout=5)
    assert first_entry.recorded_at == limit - timedelta(microseconds=1)
    assert first_entry.target_end == first_entry.recorded_at + timedelta(hours=1)
    assert json.loads(first_entry.payload)["proposal"]["register_before"] == limit.isoformat()
    now = limit + timedelta(days=2)
    reopened = reg.ForecastJournal(journal.path)
    assert reopened.register(plan, item, review) == first_entry
    assert reopened.verify_recovery((first_entry.digest,)) == 1
    assert reopened.entries("demo") == (first_entry,)


def test_cannot_drop_or_extend_expiry_using_the_same_review(journal, demo, args, monkeypatch):
    plan, item, original_review = args
    limit = demo.AT + timedelta(minutes=10)
    bounded = replace(plan, register_before=limit)
    review = demo.fixture_review(bounded, item, demo.AT)
    monkeypatch.setattr(reg, "_now", lambda: demo.AT)
    for other in (plan, replace(plan, register_before=limit + timedelta(microseconds=1))):
        with pytest.raises(ValueError, match="approved review"):
            journal.register(other, item, review)
    with pytest.raises(ValueError, match="approved review"):
        journal.register(bounded, item, original_review)
    assert journal.entries("demo") == ()
    with pytest.raises(ValueError, match="timezone-aware"):
        replace(plan, register_before=limit.replace(tzinfo=None))
    with pytest.raises(ValueError, match="after draft"):
        replace(plan, register_before=demo.AT)
    # No new field is added to the wire representation of an unbounded rehearsal.
    entry = journal.register(*args)
    assert "register_before" not in json.loads(entry.payload)["proposal"]
    assert entry.digest == reg.ForecastJournal(journal.path).register(*args).digest


def test_recovery_rechecks_registration_window(journal, demo, args, monkeypatch, tmp_path):
    plan, item, _ = args
    stop = demo.AT + timedelta(seconds=1)
    plan = replace(plan, register_before=stop)
    review = demo.fixture_review(plan, item, demo.AT)
    donor = reg.ForecastJournal.create(tmp_path / "donor.sqlite")
    monkeypatch.setattr(reg, "_now", lambda: demo.AT)
    row = donor.register(plan, item, review)
    # A damaged import moved both clocks but kept the original approved payload.
    wrong = replace(row, recorded_at=stop, target_end=stop + timedelta(hours=1))
    _import_damaged_event(journal.path, wrong, reversed_order=True)
    with pytest.raises(ValueError, match="registration chain"):
        journal.verify_recovery((wrong.digest,))
    with pytest.raises(ValueError, match="registration chain"):
        journal.register(plan, item, review)


def test_registration_window_round_trips_without_losing_submicroseconds(
    journal, demo, args, monkeypatch,
):
    import pandas as pd

    plan, item, _ = args
    at = pd.Timestamp(demo.AT)
    monkeypatch.setattr(reg, "_now", lambda: demo.AT)
    for invalid in (pd.NaT, at + pd.Timedelta(1, "ns"), at + pd.Timedelta(999, "ns")):
        with pytest.raises(ValueError):
            replace(plan, register_before=invalid)
    assert journal.entries("demo") == ()
    bounded = replace(plan, register_before=at + pd.Timedelta(1000, "ns"))
    review = demo.fixture_review(bounded, item, demo.AT)
    first = journal.register(bounded, item, review)
    assert journal.verify_recovery((first.digest,)) == 1
    assert journal.register(bounded, item, review) == first
