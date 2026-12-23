"""Synthetic sessions only. Never copy the private CSV, transport IDs or saved prices here."""

import csv
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import StringIO
from pathlib import Path
from zipfile import ZipFile

import pytest


@pytest.fixture
def probe(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import verify_p1_stream

    return verify_p1_stream


def session(*, counts=True, start="2026-11-01T05:59:59.000123Z"):
    # First the book updates at unchanged prices, then only the reference updates.
    first = datetime.fromisoformat(start)
    interval = timedelta(seconds=4)
    header = (
        "observed_timestamp_ms,symbol,base_asset,inferred_underlying_ticker,bid,ask,mid,"
        "spread_bps,reference_price,reference_timestamp_ms,reference_lag_ms,"
        "external_calculation_id,book_age_ms,reference_receive_age_ms,book_update_id,"
        "observed_at_utc,available_timestamp_ms\n"
    )
    out = StringIO()
    out.write(header)
    log = [f"discovery_started observed_at_utc={(first - interval).isoformat()}"]
    events = []

    def event(name, offset, identity="test-private-id"):
        t = (first + timedelta(seconds=offset)).isoformat()
        events.append({"ws_event": name, "observed_at_utc": t, "connection_id": identity})
        log.append(f"ws_event={name} observed_at_utc={t} connection_id={identity}")

    event("connect_requested", -3, "-")
    event("open", -2)
    log.append("subscribed instruments=1 streams=2")
    frames = [
        {
            "at": (first - timedelta(microseconds=1)).isoformat(),
            "health": ["UNAVAILABLE"] * 2,
            "age": [None, None],
        }
    ]
    for i, (key, book_age) in enumerate([(5, 200), (6, 200), (6, 4200)]):
        t = first + i * interval
        if i == 2:
            event("ping", 5)
        ms = int(t.timestamp()) * 1000
        csv.writer(out, lineterminator="\n").writerow(
            [
                ms,
                "SPYBUSDT",
                "SPY",
                "SPY",
                99.0,
                101.0,
                100,
                200,
                100.0,
                ms - 100,
                100,
                1,
                book_age,
                50,
                key,
                t.isoformat(),
                ms,
            ]
        )
        frame = {
            "at": t.isoformat(),
            "health": ["HEALTHY" if i < 2 else "STALE", "HEALTHY"],
            "age": [0.200123 if i < 2 else 4.200123, 0.100123],
            "bid": 99.0,
            "ask": 101.0,
            "book_update_id": key,
            "reference_price": 100.0,
        }
        if counts:
            report = {
                "book": {"accepted": 1} if i < 2 else {},
                "reference": {"accepted": 2},
                "observed_at_utc": (t - timedelta(milliseconds=1)).isoformat(),
            }
            log.append("ws_quality=" + json.dumps(report))
            frame.update(
                bookAgeMs=book_age,
                referenceReceiveAgeMs=50,
                referenceValidUtc=(
                    datetime.fromtimestamp(ms // 1000, UTC) - timedelta(milliseconds=100)
                ).isoformat(),
                callbacks=report,
            )
        log.append("sample=1/1 mean_basis=0.00bps max_gross_edge=0.00bps")
        frames.append(frame)
    event("cleanup_requested", 9, "-")
    event("close", 10)
    frames.append(
        {
            "at": (first + timedelta(seconds=38)).isoformat(),
            "health": ["STALE"] * 2,
            "age": [34.200123, 30.100123],
            "bid": 99.0,
            "ask": 101.0,
            "book_update_id": 6,
            "reference_price": 100.0,
        }
    )
    manifest = {"symbol": "SPYBUSDT", "rows": 3, "events": events, "frames": frames}
    if counts:
        manifest.update(
            commit="synthetic",
            uniqueBookIds=2,
            uniqueReferenceTimes=3,
            quality={"book": {"accepted": 2}, "reference": {"accepted": 6}},
        )
    return out.getvalue(), log, manifest


def bundle(probe, tmp_path, monkeypatch, data, *, pin=True):
    quotes, lines, manifest = data
    raw, log = quotes.encode(), "\n".join(lines).encode()
    csv_id = sha256(raw).hexdigest()
    log_id = sha256(log).hexdigest()
    manifest.update(csvSha256=csv_id, logSha256=log_id)
    if pin:
        batch = probe.Batch(
            "synthetic", csv_id, log_id, 3, 1, manifest.get("commit"), "quality" in manifest
        )
        monkeypatch.setattr(probe, "BATCHES", (batch,))
    path = tmp_path / "private.zip"
    with ZipFile(path, "w") as z:
        z.writestr("observed.csv", raw)
        z.writestr("observed.log", log)
        z.writestr("replay.json", json.dumps(manifest))
        z.writestr("verify.py", "raise SystemExit('embedded code must never run')")
    return path


@pytest.mark.parametrize(
    "counts,start",
    [
        (True, "2026-11-01T05:59:59.000123Z"),
        (False, "2026-03-08T06:59:59.000123Z"),
        (True, "2026-12-31T23:59:59.000123Z"),
    ],
)
def test_flat_prices_can_have_new_messages_or_stale_books(
    probe,
    tmp_path,
    monkeypatch,
    counts,
    start,
    capsys,
):
    path = bundle(probe, tmp_path, monkeypatch, session(counts=counts, start=start))
    before = path.read_bytes()
    assert probe.main([str(path)]) == 0
    raw = capsys.readouterr().out
    report = json.loads(raw)
    assert report["cutoffs"] == 5
    assert report["observed_health"] == {"HEALTHY/HEALTHY": 2, "STALE/HEALTHY": 1}
    assert report["unchanged_book_with_new_id"] == 1
    assert report["unchanged_reference_with_new_time"] == 2
    assert report["pings"] == 1
    assert report["close_after_cleanup"] is True
    assert report["callbacks"] == (
        {"book": {"accepted": 2}, "reference": {"accepted": 6}} if counts else None
    )
    assert "test-private-id" not in raw and str(path) not in raw and "bid" not in raw
    assert path.read_bytes() == before and list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("member", ["quotes", "log"])
def test_must_use_exact_capture_and_log_as_a_pair(probe, tmp_path, monkeypatch, member, capsys):
    raw, lines, saved = session()
    bundle(probe, tmp_path, monkeypatch, (raw, lines, saved))
    if member == "quotes":
        raw += "\n"
    else:
        lines.append("")
    path = bundle(probe, tmp_path, monkeypatch, (raw, lines, saved), pin=False)
    assert probe.main([str(path)]) == 2
    report = capsys.readouterr().out
    assert json.loads(report)["error"] == "unrecognized input pair"
    assert "private" not in report and "HEALTHY" not in report


@pytest.mark.parametrize(
    "failure",
    [
        "late-discovery",
        "duplicate-discovery",
        "counter-on-unchanged-id",
        "missing-report",
        "clock-after-sample",
        "ping-other-connection",
        "peer-close",
        "same-id-new-receipt",
        "wrong-clock",
        "wrong-health",
        "wrong-count",
        "first-visible-early",
        "unchanged-price-wrong-key",
        "early-report",
        "lag",
        "bad-count",
    ],
)
def test_input_consistency_checked_even_with_matching_pins(
    probe,
    tmp_path,
    monkeypatch,
    failure,
):
    raw, lines, saved = session()
    report_index = max(i for i, line in enumerate(lines) if line.startswith("ws_quality="))
    if failure == "late-discovery":
        lines[0] = "discovery_started observed_at_utc=" + saved["frames"][1]["at"]
    elif failure == "duplicate-discovery":
        lines.insert(3, lines[0])
    elif failure == "counter-on-unchanged-id":
        lines[report_index] = lines[report_index].replace('"book": {}', '"book": {"accepted": 1}')
        saved["frames"][3]["callbacks"]["book"] = {"accepted": 1}
        saved["quality"]["book"]["accepted"] = 3
    elif failure == "missing-report":
        lines.pop(report_index)
    elif failure == "clock-after-sample":
        data = saved["frames"][3]["callbacks"]
        data["observed_at_utc"] = saved["frames"][4]["at"]
        lines[report_index] = "ws_quality=" + json.dumps(data)
    elif failure == "ping-other-connection":
        ping = next(i for i, line in enumerate(lines) if line.startswith("ws_event=ping"))
        lines[ping] = lines[ping].replace("test-private-id", "other")
        saved["events"][2]["connection_id"] = "other"
    elif failure == "peer-close":
        lines[-2:] = reversed(lines[-2:])
        saved["events"][-2:] = reversed(saved["events"][-2:])
    elif failure == "same-id-new-receipt":
        raw = raw.replace(",4200,50,6,", ",4199,50,6,")
        saved["frames"][3].update(bookAgeMs=4199, age=[4.199123, 0.100123])
        saved["frames"][4]["age"][0] = 34.199123
    elif failure == "lag":
        raw = raw.replace(",100,1,200,", ",101,1,200,")
    elif failure == "early-report":
        report = saved["frames"][3]["callbacks"]
        at = datetime.fromisoformat(report["observed_at_utc"])
        report["observed_at_utc"] = (at - timedelta(seconds=1)).isoformat()
        lines[report_index] = "ws_quality=" + json.dumps(report)
    elif failure == "bad-count":
        report = saved["frames"][3]["callbacks"]
        report["book"]["duplicate"] = -1
        lines[report_index] = "ws_quality=" + json.dumps(report)
    elif failure == "wrong-clock":
        saved["frames"][1]["age"][0] += 0.000001
    elif failure == "wrong-health":
        saved["frames"][3]["health"][0] = "HEALTHY"
    elif failure == "wrong-count":
        saved["quality"]["book"]["accepted"] = 3
    elif failure == "first-visible-early":
        saved["frames"][0]["health"][1] = "HEALTHY"
    else:
        saved["frames"][2]["book_update_id"] -= 1
    with pytest.raises(probe.Mismatch):
        probe.verify(bundle(probe, tmp_path, monkeypatch, (raw, lines, saved)))


def test_damaged_or_incomplete_archives_do_not_leak_paths(probe, tmp_path, capsys):
    path = tmp_path / "private.zip"
    for make in ("missing", "bad", "too big", "missing files"):
        if make == "bad":
            path.write_bytes(b"damaged")
        if make == "too big":
            path.write_bytes(b"x" * 200_000)
        if make == "missing files":
            with ZipFile(path, "w") as z:
                z.writestr("../unsafe", "ignored")
        assert probe.main([str(path)]) != 0
        output = capsys.readouterr()
        assert "private" not in output.out + output.err
        assert json.loads(output.out)["error"]
    assert not (tmp_path.parent / "unsafe").exists()


def test_another_row_with_identical_prices_is_not_the_same_capture(
    probe,
    tmp_path,
    monkeypatch,
):
    from dataclasses import replace

    original = probe.SnapshotBuilder.build

    def shifted(*args, **kwargs):
        snap = original(*args, **kwargs)
        if snap.values.get("book.capture_sequence") == 3:
            return replace(snap, values={**snap.values, "ref.capture_sequence": 2})
        return snap

    path = bundle(probe, tmp_path, monkeypatch, session())
    monkeypatch.setattr(probe.SnapshotBuilder, "build", shifted)
    with pytest.raises(ValueError, match="snapshot differs"):
        probe.verify(path)


def test_do_not_trust_repeated_member_or_duplicate_json_key(probe, tmp_path, monkeypatch):
    path = bundle(probe, tmp_path, monkeypatch, session())
    with ZipFile(path, "a") as archive, pytest.warns(UserWarning, match="Duplicate"):
        archive.writestr("observed.csv", b"extra")
    with pytest.raises(ValueError, match="duplicate input"):
        probe.verify(path)

    path = bundle(probe, tmp_path, monkeypatch, session())
    with ZipFile(path) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    with ZipFile(path, "w") as archive:
        for name, value in files.items():
            if name == "replay.json":
                value = b'{"rows": 4, ' + value[1:]
            archive.writestr(name, value)
    with pytest.raises(ValueError, match="duplicate field"):
        probe.verify(path)


@pytest.mark.parametrize("mismatch", ["instrument", "time", "sources", "quality", "empty", "type"])
def test_snapshot_must_be_for_this_instrument_cutoff_and_registration(
    probe,
    tmp_path,
    monkeypatch,
    mismatch,
):
    from dataclasses import replace

    original = probe.SnapshotBuilder.build
    tick = timedelta(microseconds=1)

    def changed(*args, **kwargs):
        snap = original(*args, **kwargs)
        if not snap.values:
            if mismatch == "empty":
                q = replace(snap.quality[0], last_event_at=snap.as_of - tick)
                return replace(snap, quality=(q, snap.quality[1]))
            return snap
        if mismatch == "instrument":
            return replace(snap, instrument_id="OTHER.BINANCE")
        if mismatch == "time":
            return replace(snap, as_of=snap.as_of + tick)
        if mismatch == "sources":
            return replace(snap, source_ids=())
        if mismatch == "quality":
            q = replace(snap.quality[0], as_of=snap.as_of - tick)
            return replace(snap, quality=(q, snap.quality[1]))
        if mismatch == "type" and snap.values["ref.capture_sequence"] == 1:
            return replace(snap, values={**snap.values, "ref.capture_sequence": True})
        return snap

    monkeypatch.setattr(probe.SnapshotBuilder, "build", changed)
    with pytest.raises(probe.Mismatch):
        probe.verify(bundle(probe, tmp_path, monkeypatch, session()))
