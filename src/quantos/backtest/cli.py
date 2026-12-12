"""Local CSV to audit-friendly JSON. Refuse to replace existing results."""

import argparse
import json
from pathlib import Path

from .replay import MAX_BYTES, Settings, replay


def main(argv=None):
    parser = argparse.ArgumentParser(description="Backtrader · 单标的历史探索")
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--strategy", choices=["sma", "target"], default="sma")
    for key in ("fast", "slow", "units", "cash", "fee_bps", "slip_bps"):
        parser.add_argument(
            "--" + key.replace("_", "-"),
            type=int if key in ("fast", "slow", "units") else float,
            default=getattr(Settings(), key),
        )
    args = vars(parser.parse_args(argv))
    source, target = args.pop("input"), args.pop("output")
    try:
        with source.open("rb") as stream:
            result = replay(stream.read(MAX_BYTES + 1), Settings(**args))
        report = json.dumps(result, allow_nan=False, indent=2)
        with target.open("x", encoding="utf-8") as stream:
            stream.write(report + "\n")
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    for name in ("strategy", "benchmark"):
        run = result[name]
        print(
            f"{name}: {len(run['orders'])} fills, value {run['final_value']:.2f}, "
            f"max drawdown {run['max_drawdown_pct']:.2f}%, pending {run['pending']}"
        )


if __name__ == "__main__":
    main()
