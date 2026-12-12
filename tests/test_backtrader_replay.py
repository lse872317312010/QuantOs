"""Check observable account behavior against manual arithmetic, independent of the engine."""

import hashlib
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from quantos.backtest import Settings, replay
from quantos.backtest.cli import main

HEADER = "timestamp,open,high,low,close,target"
SAMPLE = f"""{HEADER}
2025-11-02T01:00:00-04:00,90,100,70,100,1
2025-11-02T01:00:00-05:00,100,125,90,120,0
2025-11-02T02:00:00-05:00,110,115,90,95,1
""".encode()
OPTIONS = Settings(strategy="target", cash=1000, units=2, fee_bps=100, slip_bps=100)


def test_next_open_full_ledger_costs_unfilled_tail_and_marked_benchmark():
    report = replay(SAMPLE, OPTIONS)
    assert report["input_sha256"] == hashlib.sha256(SAMPLE).hexdigest()
    assert report["mode"] == "historical_exploration"
    assert report["timestamps"] == [f"2025-11-02T0{hour}:00:00+00:00" for hour in (5, 6, 7)]
    run = report["strategy"]
    buy, sell = run["orders"]
    assert (buy["side"], buy["signal"], buy["fill"]) == ("buy", 0, 1)
    assert (sell["side"], sell["signal"], sell["fill"]) == ("sell", 1, 2)
    assert buy["price"] == 101 and sell["price"] == pytest.approx(108.9)
    assert buy["cash"] == pytest.approx(795.98)
    assert run["fees"] == pytest.approx(2.02 + 2.178)
    assert run["equity"] == pytest.approx([1000, 1035.98, 1011.602])
    assert run["max_drawdown_pct"] == pytest.approx((1 - 1011.602 / 1035.98) * 100)
    assert run["return_pct"] == pytest.approx(1.1602)
    assert run["position"] == 0
    assert run["pending"] == {"signal": 2, "side": "buy"}
    baseline = report["benchmark"]
    assert baseline["orders"] == [buy]
    assert baseline["position"] == 2
    assert baseline["final_value"] == pytest.approx(795.98 + 2 * 95)
    assert report == replay(SAMPLE, OPTIONS)


def test_no_intrabar_lookahead_or_future_signal_leak():
    before = replay(SAMPLE, OPTIONS)
    # The opening sell price must not depend on the eventual low (or close).
    changed = SAMPLE.replace(b"110,115,90,95,1", b"110,500,110,500,0")
    after = replay(changed, OPTIONS)
    assert before["input_sha256"] != after["input_sha256"]
    assert before["strategy"]["orders"] == after["strategy"]["orders"]
    assert after["strategy"]["pending"] is None
    assert before["benchmark"]["equity"][:2] == after["benchmark"]["equity"][:2]


def test_sma_warmup_ignores_target_column_and_does_not_fill_on_same_bar():
    params = Settings(fast=1, slow=2, units=1, fee_bps=0, slip_bps=0)
    run = replay(SAMPLE, params)["strategy"]
    assert run["equity"] == [10000, 10000, 9985]
    assert run["orders"][0]["price"] == 110
    assert run["orders"][0]["signal"] == 1
    assert run["pending"] == {"signal": 2, "side": "sell"}
    assert run["position"] == 1 and run["fees"] == 0


def test_gaps_next_observation_and_millisecond_resolution():
    raw = SAMPLE.replace(b"2025-11-02T01:00:00-05:00", b"2025-11-02T05:00:00.001Z")
    raw = raw.replace(b"02T02:00:00", b"04T02:00:00")
    result = replay(raw, OPTIONS)
    assert result["strategy"]["orders"][1]["fill"] == 2
    assert result["timestamps"][2].startswith("2025-11-04")


def test_availability_is_strict_and_in_utc():
    lines = SAMPLE.decode().splitlines()
    times = ["available_at", "2025-11-02T05:59:59Z", "2025-11-02T06:55:00Z", "2025-11-02T08:00:00Z"]
    csv = "\n".join(f"{row},{t}" for row, t in zip(lines, times, strict=True)).encode()
    assert replay(csv, OPTIONS)["availability"] == "checked"
    assert replay(SAMPLE, OPTIONS)["availability"] == "assumed_before_next_open"
    for late in (b"06:00:00", b"06:00:01", b"04:59:00"):
        with pytest.raises(ValueError, match="可用"):
            replay(csv.replace(b"05:59:59", late), OPTIONS)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"close", b"open"),
        (b"target", b"signal"),
        (b"close,target", b"close"),
        (b"-04:00", b""),
        (b"-04:00", b"-05:00"),
        (b"-04:00", b"-06:00"),
        (b"-04:00", b".000001Z"),
        (b"-04:00", b"+01:60"),
        (b"2025-", b"2099-"),
        (b",70,", b",nan,"),
        (b",70,", b",0,"),
        (b",70,", b",91,"),
        (b",125,", b",inf,"),
        (b",125,", b",110,"),
        (b",1\n", b",2\n"),
        (b",1\n", b"\n"),
        (b",1\n", b",1,2\n"),
    ],
)
def test_malformed_or_late_inputs_fail_closed(old, new):
    with pytest.raises(ValueError):
        replay(SAMPLE.replace(old, new), OPTIONS)


@pytest.mark.parametrize(
    "change",
    [
        {"units": True},
        {"units": 0},
        {"fast": 15},
        {"cash": float("nan")},
        {"strategy": "unsafe"},
        {"slip_bps": -1},
        {"fee_bps": float("inf")},
    ],
)
def test_invalid_parameters(change):
    with pytest.raises(ValueError):
        replace(OPTIONS, **change)


def test_broker_margin_failure_and_insufficient_history():
    with pytest.raises(ValueError, match="Margin"):
        replay(SAMPLE, replace(OPTIONS, cash=201))
    with pytest.raises(ValueError, match="至少"):
        replay(SAMPLE)
    with pytest.raises(ValueError, match="4 MiB"):
        replay(b"x" * (4 * 1024 * 1024 + 1))


def test_cli_round_trip_and_no_overwrite(tmp_path):
    demo = Path(__file__).parents[1] / "examples/backtrader_demo.csv"
    target = tmp_path / "report.json"
    args = ["--input", str(demo), "--output", str(target)]
    main(args)
    original = target.read_bytes()
    assert json.loads(original) == replay(demo.read_bytes())
    with pytest.raises(SystemExit):
        main(args + ["--units", "1"])
    assert target.read_bytes() == original


def test_import_does_not_require_engine():
    # Simulate a base install even on CI with the optional extra installed.
    check = """import sys
sys.modules['backtrader'] = None
from quantos.backtest import Settings, replay
try:
    replay(sys.stdin.buffer.read(), Settings(strategy='target'))
except RuntimeError as exc:
    assert '[backtest]' in str(exc)
else:
    raise AssertionError('missing optional backend must be explicit')
"""
    subprocess.run([sys.executable, "-c", check], input=SAMPLE, check=True)


def test_precomputed_sma_matches_strict_prefix_replays():
    demo = (Path(__file__).parents[1] / "examples/backtrader_demo.csv").read_bytes()
    full = replay(demo)["strategy"]
    for length in (16, 21, 36, 64, 104):
        prefix = replay(b"\n".join(demo.splitlines()[: length + 1]))["strategy"]
        assert prefix["equity"] == full["equity"][:length]
        assert prefix["orders"] == [o for o in full["orders"] if o["fill"] < length]


def test_gap_above_available_cash_cannot_be_reported_as_success():
    gap = SAMPLE.replace(b"100,125,90,120", b"600,610,590,600")
    with pytest.raises(ValueError, match="Margin"):
        replay(gap, OPTIONS)


def test_plain_ohlc_and_optional_volume():
    bare = b"\n".join(row.rsplit(b",", 1)[0] for row in SAMPLE.splitlines())
    opts = Settings(fast=1, slow=2)
    assert replay(bare, opts)["strategy"] == replay(SAMPLE, opts)["strategy"]
    with pytest.raises(ValueError, match="target"):
        replay(bare, OPTIONS)
    volume = SAMPLE.replace(b"target", b"volume").replace(b",0\n", b",100\n")
    assert replay(volume, opts)["strategy"] == replay(bare, opts)["strategy"]
    with pytest.raises(ValueError, match="成交量"):
        replay(volume.replace(b",100\n", b",0\n"), opts)
