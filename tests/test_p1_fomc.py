"""Only synthetic paragraphs enter the temporary audit database in these tests."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from quantos.data.fomc import EXTRACTION_VERSION, FomcArchive, StatementVersion
from quantos.evidence.fomc import FomcStatementEvidenceProvider

BODY = b"<p>A &amp; B</p><p>Second</p><p>Third</p><p>Fourth</p><p>Last</p>"
TEXT = {1: "A & B", 2: "Second", 5: "Last"}


@pytest.fixture
def probe(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import verify_p1_fomc as probe
    import verify_p1_pair as pair

    digest = sha256(BODY).hexdigest()
    monkeypatch.setattr(probe, "BODY_BYTES", len(BODY))
    monkeypatch.setattr(probe, "BODY_SHA", digest)
    for number, text in TEXT.items():
        key = json.dumps([probe.URI, digest, number, EXTRACTION_VERSION]).encode()
        monkeypatch.setitem(pair.CITATIONS, number, sha256(key).hexdigest())
        monkeypatch.setitem(pair.PARAGRAPH_SHA, number, sha256(text.encode()).hexdigest())
    return probe


def test_current_receipt_reopens_and_reports_only_checked_paragraphs(probe, monkeypatch):
    writes = []
    record = FomcArchive.record

    def track(self, *args, **kwargs):
        version = record(self, *args, **kwargs)
        writes.append((self, version))
        return version

    monkeypatch.setattr(FomcArchive, "record", track)
    lookup = FomcArchive.as_of

    def read(self, *args, **kwargs):
        assert self is not writes[0][0]
        return lookup(self, *args, **kwargs)

    monkeypatch.setattr(FomcArchive, "as_of", read)
    header = b"<p>Unrelated header</p>"
    page = header + BODY + b"<footer/>"
    start = datetime.now(UTC)
    result = probe.verify(page)
    [(archive, version)] = writes
    assert start <= version.first_seen_at <= version.recorded_at <= datetime.now(UTC)
    assert not Path(archive.raw_storage_path).exists()
    assert result == {
        "url": probe.URI,
        "attribution": version.attribution,
        "pageSha256": sha256(page).hexdigest(),
        "pageBytes": len(page),
        "bodyStart": len(header),
        "bodyBytes": len(BODY),
        "bodySha256": sha256(BODY).hexdigest(),
        "extraction": EXTRACTION_VERSION,
        "paragraphs": [
            {"number": n, "text": text, "evidenceId": probe.CITATIONS[n]}
            for n, text in TEXT.items()
        ],
    }


@pytest.mark.parametrize("changed", [BODY[:-1], BODY.replace(b"Third", b"Other")])
def test_bad_bytes_outside_the_reviewed_paragraphs_still_fail(probe, changed):
    with pytest.raises(ValueError, match="approved statement"):
        probe.verify(changed)


def test_different_text_under_the_same_extractor_and_id_is_rejected(probe, monkeypatch):
    original = StatementVersion.paragraphs

    def shifted(self):
        rows = original(self)
        return (*rows[:4], rows[2])

    monkeypatch.setattr(StatementVersion, "paragraphs", shifted)
    with pytest.raises(ValueError, match="paragraph 5"):
        probe.verify(BODY)


def test_consistent_but_unpinned_id_is_rejected(probe, monkeypatch):
    original = FomcStatementEvidenceProvider._link

    def changed(self, version):
        link = original(self, version)
        return replace(link, evidence_id="0" * 64) if self.paragraph_number == 1 else link

    monkeypatch.setattr(FomcStatementEvidenceProvider, "_link", changed)
    with pytest.raises(ValueError, match="paragraph 1"):
        probe.verify(BODY)


def test_summary_drift_with_correct_id_is_rejected(probe, monkeypatch):
    original = FomcStatementEvidenceProvider.collect_evidence

    def changed(self, **kwargs):
        (row,) = original(self, **kwargs)
        return (replace(row, summary="Wrong") if self.paragraph_number == 2 else row,)

    monkeypatch.setattr(FomcStatementEvidenceProvider, "collect_evidence", changed)
    with pytest.raises(ValueError, match="paragraph 2"):
        probe.verify(BODY)


def test_resolved_link_must_recover_the_same_observation(probe, monkeypatch):
    original = probe.resolve_fomc_link

    def changed(*args, **kwargs):
        row = original(*args, **kwargs)
        return replace(row, metadata={**row.metadata, "recorded_at": "wrong clock"})

    monkeypatch.setattr(probe, "resolve_fomc_link", changed)
    with pytest.raises(ValueError, match="paragraph 1"):
        probe.verify(BODY)


@pytest.mark.parametrize("exact", [False, True])
def test_catalog_exposing_a_version_one_microsecond_early_is_rejected(probe, monkeypatch, exact):
    original = FomcArchive.as_of

    def early(self, uri, cutoff, *, version_id=None):
        if (version_id is not None) == exact:
            cutoff += timedelta(microseconds=1)
        return original(self, uri, cutoff, version_id=version_id)

    monkeypatch.setattr(FomcArchive, "as_of", early)
    with pytest.raises(ValueError, match="before"):
        probe.verify(BODY)


def test_cli_errors_never_echo_private_paths_or_exception_text(probe, tmp_path, capsys, monkeypatch):
    path = tmp_path / "private-input"
    assert probe.main([str(path)]) == 1
    output = capsys.readouterr()
    assert not output.out and output.err and str(path) not in output.err

    with pytest.raises(SystemExit) as failure:
        probe.main(["page", str(path)])
    assert failure.value.code == 2
    assert str(path) not in capsys.readouterr().err

    path.write_bytes(BODY)

    def fail(_):
        raise ValueError(f"private excerpt {path}")

    monkeypatch.setattr(probe, "verify", fail)
    assert probe.main([str(path)]) == 1
    output = capsys.readouterr()
    assert not output.out and output.err
    assert str(path) not in output.err and "private excerpt" not in output.err
