"""Verify real replay artifacts through the offline CLI, including rejected scenarios."""

import json
from dataclasses import replace
from hashlib import sha256

import pytest

from quantos.backtest import Settings, compare_costs, replay
from quantos.backtest.verify import main
from quantos.chart.candles import Candle
from quantos.chart.replay import chart_replay, closed_csv

RAW = b"""timestamp,open,high,low,close,target,available_at
2025-11-02T01:00:00-04:00,100,100,100,100,1,2025-11-02T05:59Z
2025-11-02T01:00:00-05:00,100,100,100,100,0,2025-11-02T06:59Z
2025-11-02T02:00:00-05:00,100,100,100,100,1,2025-11-02T07:59Z
"""
OPTIONS = Settings(strategy="target", units=2, fee_bps=100, slip_bps=100)


@pytest.fixture
def check(tmp_path, capsys):
    source, report = tmp_path / "private.csv", tmp_path / "private.json"

    def run(raw, saved, *args, code=0):
        doc = saved if isinstance(saved, bytes) else json.dumps(saved).encode()
        source.write_bytes(raw)
        report.write_bytes(doc)
        status = 0
        try:
            main(["--input", str(source), "--report", str(report), *args])
        except SystemExit as exc:
            status = exc.code
        out, err = capsys.readouterr()
        assert source.read_bytes() == raw and report.read_bytes() == doc
        assert status == code, (out, err)
        if code == 2:
            assert not out and "private" not in err and 0 < len(err) < 500
            return
        assert not err
        return json.loads(out)

    return run


def test_original_bytes_settings_both_ledgers_and_time_policy(check):
    saved = replay(RAW, OPTIONS)
    result = check(RAW, saved)
    assert result["input_sha256"] == sha256(RAW).hexdigest()
    assert result["kind"] == "ohlc" and result["availability"] == "checked"
    assert result["settings"] == saved["settings"] and not result["source_verified"]
    check(RAW.rstrip(), saved, code=2)
    for change in (b"06:00", b"06:01"):
        late = RAW.replace(b"05:59", change)
        check(late, dict(saved, input_sha256=sha256(late).hexdigest()), code=2)
    check(RAW, dict(saved, mode="prospective"), code=2)
    check(RAW, dict(saved, engine_version="older"), code=2)
    check(RAW, dict(saved, settings=dict(saved["settings"], units=1)), code=2)
    saved["strategy"]["pending"]["side"] = "sell"
    check(RAW, saved, code=2)
    saved = replay(RAW, OPTIONS)
    saved["benchmark"]["orders"][0]["fill"] = True
    check(RAW, saved, code=2)


@pytest.mark.parametrize(("cash", "status", "failed"), [
    (1000, "complete", []), (205, "partial", ["double"]),
    (199, "failed", ["zero", "configured", "double"]),
])
def test_reproducing_a_failed_scenario_keeps_it_failed(check, cash, status, failed):
    saved = compare_costs(RAW, replace(OPTIONS, cash=cash))
    result = check(RAW, saved, code=1 if failed else 0)
    assert result["reproduced"] and result["run_status"] == status
    assert result["failed_cases"] == failed
    case = saved["cases"][-1]
    if failed:
        case["error"] = "private"
    else:
        case["report"]["benchmark"]["equity"][1] += 1
    check(RAW, saved, code=2)
    saved["cases"].pop()
    check(RAW, saved, code=2)


@pytest.fixture
def download():
    candles = []
    for i, close in enumerate([99.0, 105.0, 95.0]):
        start = 1_735_689_600_000 + i * 60_000
        candles.append(Candle(
            symbol="BTCUSDT", interval="1m", open_ms=start, close_ms=start + 59_999,
            open=100, high=110.0, low=90.0, close=close, closed=True,
            as_of_ms=start + 60_000, received_ms=start + 60_015, volume=i * 10.0,
        ))
    raw = closed_csv(candles)
    saved = chart_replay(candles, Settings(fast=1, slow=2, units=1))
    saved["chart"]["ohlc_csv"] = raw.decode()
    saved["strategy"]["equity"][0] = 10000  # Browser JSON.stringify(10000.0).
    return raw, saved


def test_download_distinguishes_internal_checks_from_independent_digest(check, download):
    raw, saved = download
    digest = sha256(json.dumps(saved).encode()).hexdigest()
    result = check(raw, saved, "--require-chart", "--report-sha256", digest)
    assert result["report_digest_checked"] and result["report_sha256"] == digest
    assert result["kind"] == "chart" and result["volume_check"] == "report_only"
    assert result["zero_volume_count"] == 1
    assert not result["source_verified"] and result["availability"] == "assumed_before_next_open"
    saved["chart"]["base_volumes"][2] += 1
    assert not check(raw, saved)["report_digest_checked"]
    check(raw, saved, "--report-sha256", digest, code=2)
    del saved["chart"]
    check(raw, saved, "--require-chart", code=2)


def test_browser_integer_spelling_above_2_to_53_does_not_mask_edits(check):
    raw = b"""timestamp,open,high,low,close
2025-01-01T00:00Z,1,1,1,1
2025-01-01T00:01Z,1,2,1,1.25
2025-01-01T00:02Z,1,1e12,1,234567890123.4568
"""
    saved = replay(raw, Settings(fast=1, slow=2, units=1_000_000, cash=1_000_000_000))
    saved["strategy"]["final_value"] = 234567891122456100  # JSON.stringify(2.345678911224561e17)
    check(raw, saved)
    saved["strategy"]["final_value"] += 1
    check(raw, saved, code=2)


@pytest.mark.parametrize("index", [1, 2])
def test_zero_volume_on_benchmark_or_strategy_fill_fails_even_with_updated_count(
    check, download, index,
):
    raw, saved = download
    saved["chart"]["base_volumes"][index] = 0
    saved["chart"]["zero_volume_count"] += 1
    check(raw, saved, code=2)


def test_export_metadata_and_future_timestamps_cannot_override_input(check, download, monkeypatch):
    raw, saved = download
    chart = saved["chart"]
    now = chart["received_ms"]
    monkeypatch.setattr("quantos.chart.replay.time_ns", lambda: now * 1_000_000)
    check(raw, saved)
    for change in (
        {"received_ms": now + 1}, {"as_of_ms": now + 1, "received_ms": now + 1},
        {"received_ms": chart["as_of_ms"] - 1}, {"as_of_ms": chart["last_close_ms"] - 1},
        {"ohlc_csv": raw.decode().rstrip()}, {"interval": "5m"}, {"source": "private"},
        {"base_volumes": [0, 10]}, {"base_volumes": [0, True, 20]}, {"zero_volume_count": 0},
    ):
        check(raw, dict(saved, chart=dict(chart, **change)), code=2)


def test_bounded_strict_input_without_echoing_file_contents(check, monkeypatch):
    doc = json.dumps(replay(RAW, OPTIONS)).encode()
    for bad in (b"private", b"[]", b"[" * 2000, b'{"settings": {},' + doc[1:],
                doc.replace(b'"fill": 1', b'"fill": Infinity'),
                doc.replace(b'"price": 101.0', b'"price": 101.00000000000000001')):
        check(RAW, bad, code=2)
    monkeypatch.setattr("quantos.backtest.verify.MAX_REPORT_BYTES", len(doc) - 1)
    check(RAW, doc, code=2)

def test_duplicate_flags_abbreviations_and_path_leaks_are_refused(check, download, tmp_path):
    raw, saved = download
    digest = sha256(json.dumps(saved).encode()).hexdigest()
    for invalid in (
        ["--input", str(tmp_path / "private.csv")],
        ["--report", str(tmp_path / "private.json")],
        ["--report-sha256", "0" * 64, "--report-sha256", digest],
        ["--report-sha", digest], ["--require-chart", "--require-chart"],
        ["/private/name"],
    ):
        check(raw, saved, *invalid, code=2)
