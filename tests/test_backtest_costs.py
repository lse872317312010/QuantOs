"""Historical scenario comparison, including failure and provenance paths."""

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from quantos.backtest import Settings, compare_costs, replay
from quantos.backtest.cli import main

DEMO = Path(__file__).parents[1] / "examples/backtrader_demo.csv"
FLAT = b"""timestamp,open,high,low,close,target
2025-11-02T01:00:00-04:00,100,100,100,100,1
2025-11-02T01:00:00-05:00,100,100,100,100,0
2025-11-02T02:00:00-05:00,100,100,100,100,1
"""
OPTIONS = Settings(strategy="target", cash=1000, units=2, fee_bps=100, slip_bps=100)


@pytest.mark.parametrize("rule", ["sma", "target"])
def test_costs_match_independent_runs_for_each_portfolio(rule):
    raw = DEMO.read_bytes()
    params = Settings(strategy=rule, fast=3, slow=12, units=3, fee_bps=2.5, slip_bps=1.25)
    study = compare_costs(raw, params)
    assert study["status"] == "complete"
    assert study["mode"] == "historical_exploration"
    assert study["input_sha256"] == hashlib.sha256(raw).hexdigest()
    assert [c["id"] for c in study["cases"]] == ["zero", "configured", "double"]
    for i, case in enumerate(study["cases"]):
        assert case["multiplier"] == i
        assert case["report"] == replay(raw, replace(params, fee_bps=i * 2.5, slip_bps=i * 1.25))
        assert case["report"]["input_sha256"] == study["input_sha256"]
    assert compare_costs(raw, params) == study


def test_round_trip_and_open_benchmark_use_their_own_actual_fills():
    study = compare_costs(FLAT, OPTIONS)
    for i, case in enumerate(study["cases"]):
        strategy, hold = (case["report"][key] for key in ("strategy", "benchmark"))
        # 2 units at 100+i and 100-i. Fees on actual notional total 4*i.
        assert strategy["final_value"] == pytest.approx(1000 - 8 * i)
        assert strategy["fees"] == pytest.approx(4 * i)
        assert strategy["max_drawdown_pct"] == pytest.approx(0.8 * i)
        assert strategy["pending"] == {"signal": 2, "side": "buy"}
        assert hold["final_value"] == pytest.approx(1000 - 2 * i - 2 * (100 + i) * i / 100)
        assert hold["position"] == 2
        assert hold["orders"] == strategy["orders"][:1]


@pytest.mark.parametrize(
    "cash,expected,status",
    [
        (205, [True, True, False], "partial"),
        (200, [True, False, False], "partial"),
        (199, [False, False, False], "failed"),
    ],
)
def test_not_enough_cash_keeps_all_failed_cases_without_fake_metrics(cash, expected, status):
    study = compare_costs(FLAT, replace(OPTIONS, cash=cash))
    assert study["status"] == status
    assert ["report" in c for c in study["cases"]] == expected
    for case in study["cases"]:
        if case["status"] == "failed":
            assert "Margin" in case["error"]
            assert "report" not in case


def test_baseline_failure_is_not_a_strategy_success():
    raw = FLAT.replace(b",1\n", b",0\n")
    study = compare_costs(raw, replace(OPTIONS, cash=205))
    assert study["status"] == "partial"
    assert "hold" in study["cases"][2]["error"]
    assert "report" not in study["cases"][2]


def test_unsupported_costs_not_clipped_and_no_fake_difference_at_zero():
    study = compare_costs(FLAT, replace(OPTIONS, fee_bps=501, slip_bps=0))
    assert study["status"] == "partial"
    case = study["cases"][-1]
    assert case["fee_bps"] == 1002 and "1000" in case["error"]
    free = compare_costs(FLAT, replace(OPTIONS, fee_bps=0, slip_bps=0))
    assert all(case["report"] == free["cases"][0]["report"] for case in free["cases"])


def test_invalid_input_and_late_bar_block_entire_comparison():
    with pytest.raises(ValueError, match="严格递增"):
        compare_costs(FLAT.replace(b"-04:00", b"-05:00"), OPTIONS)
    times = [b"available_at", b"2025-11-02T06:00Z", b"2025-11-02T06:50Z", b"2025-11-02T07:20Z"]
    data = b"\n".join(r + b"," + t for r, t in zip(FLAT.splitlines(), times, strict=True))
    with pytest.raises(ValueError, match="可用"):
        compare_costs(data, OPTIONS)
    study = compare_costs(data.replace(b"T06:00Z", b"T05:59Z"), OPTIONS)
    assert all(c["report"]["availability"] == "checked" for c in study["cases"])


def test_cli_writes_partial_report_before_nonzero_exit(tmp_path):
    src = tmp_path / "bars.csv"
    src.write_bytes(FLAT)
    out = tmp_path / "test.json"
    args = [
        "--input",
        str(src),
        "--output",
        str(out),
        "--strategy",
        "target",
        "--units",
        "2",
        "--fee-bps",
        "100",
        "--slip-bps",
        "100",
        "--compare-costs",
    ]
    with pytest.raises(SystemExit) as err:
        main(args + ["--cash", "205"])
    assert err.value.code == 1
    saved = out.read_bytes()
    assert json.loads(saved) == compare_costs(FLAT, replace(OPTIONS, cash=205))
    with pytest.raises(SystemExit) as err:
        main(args)
    assert err.value.code == 2
    assert out.read_bytes() == saved


def test_cli_complete_and_bad_input(tmp_path):
    output = tmp_path / "report.json"
    main(["--input", str(DEMO), "--output", str(output), "--compare-costs"])
    assert json.loads(output.read_text()) == compare_costs(DEMO.read_bytes())
    bad = tmp_path / "bad.json"
    with pytest.raises(SystemExit) as err:
        main(["--input", str(output), "--output", str(bad), "--compare-costs"])
    assert err.value.code == 2 and not bad.exists()
