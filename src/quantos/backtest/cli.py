"""Local CSV to audit-friendly JSON. Refuse to replace existing results."""

import argparse
import json
from pathlib import Path

from .replay import MAX_BYTES, Settings, compare_costs, replay


def main(argv=None):
    parser = argparse.ArgumentParser(description="Backtrader · 单标的历史探索")
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--strategy", choices=["sma", "target"], default="sma")
    parser.add_argument("--compare-costs", action="store_true", help="比较零成本、当前及双倍成本")
    for key in ("fast", "slow", "units", "cash", "fee_bps", "slip_bps"):
        parser.add_argument(
            "--" + key.replace("_", "-"),
            type=int if key in ("fast", "slow", "units") else float,
            default=getattr(Settings(), key),
        )
    args = vars(parser.parse_args(argv))
    comparison = args.pop("compare_costs")
    runner = compare_costs if comparison else replay
    source, target = args.pop("input"), args.pop("output")
    try:
        with source.open("rb") as stream:
            result = runner(stream.read(MAX_BYTES + 1), Settings(**args))
        report = json.dumps(result, allow_nan=False, indent=2)
        with target.open("x", encoding="utf-8") as stream:
            stream.write(report + "\n")
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    if not comparison:
        _summary(result)
        return
    for case in result["cases"]:
        print(f"{case['id']} (fee {case['fee_bps']} bp, slip {case['slip_bps']} bp)")
        if case["status"] == "complete":
            _summary(case["report"])
        else:
            print(f"  failed: {case['error']}")
    if result["status"] != "complete":
        parser.exit(1, f"部分或全部场景失败，完整结果已保存到 {target}\n")


def _summary(result):
    for name in ("strategy", "benchmark"):
        run = result[name]
        print(
            f"{name}: {len(run['orders'])} fills, value {run['final_value']:.2f}, "
            f"max drawdown {run['max_drawdown_pct']:.2f}%, pending {run['pending']}"
        )


if __name__ == "__main__":
    main()
