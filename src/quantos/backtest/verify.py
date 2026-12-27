"""Reproduce one local historical report. Never use its embedded CSV as the input."""

import argparse
import csv
import io
import json
import math
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from quantos.chart.candles import PERIODS_MS, Candle
from quantos.chart.replay import chart_replay
from quantos.chart.window import HISTORY

from .replay import MAX_BYTES, PRICES, Settings, _instant, compare_costs, replay

MAX_REPORT_BYTES = 32 * 1024 * 1024


class _Mismatch(Exception):
    """Only fixed, safe diagnostics reach the terminal."""


def _read(path: Path, limit: int) -> bytes:
    if not path.is_file():
        raise _Mismatch("请提供本地 CSV 和 JSON 文件")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise _Mismatch("CSV 上限为 4 MiB，JSON 上限为 32 MiB")
    return data


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise _Mismatch("报告中有重复字段")
    return obj


def _number(token: str) -> float:
    value = float(token)
    # Reject overflows and edits that would silently round back to the original.
    if not math.isfinite(value) or Decimal(token) != Decimal(str(value)):
        raise _Mismatch("报告中的数字无效或精度丢失")
    return value


def _same(expected, saved) -> bool:
    if isinstance(expected, dict):
        return (isinstance(saved, dict) and expected.keys() == saved.keys()
                and all(_same(value, saved[key]) for key, value in expected.items()))
    if isinstance(expected, list):
        return (isinstance(saved, list) and len(expected) == len(saved)
                and all(_same(x, y) for x, y in zip(expected, saved, strict=True)))
    # Browser JSON uses integer spelling for 1.0 and even for 2.345678911224561e17.
    # Compare the shortest round-trip decimal exactly, excluding true and false.
    if type(expected) is float and type(saved) is int:
        return Decimal(str(expected)) == saved
    return type(expected) is type(saved) and expected == saved


def _chart(raw: bytes, settings: Settings, chart: dict) -> dict:
    text = raw.decode()
    rows = csv.reader(io.StringIO(text), strict=True)
    volumes = chart["base_volumes"]
    if (not isinstance(volumes, list) or len(volumes) > HISTORY
            or chart["received_ms"] < chart["as_of_ms"] or chart["ohlc_csv"] != text
            or tuple(next(rows, ())) != ("timestamp", *PRICES)):
        raise _Mismatch("图表窗口、接收时间或内嵌 CSV 不一致")
    period = PERIODS_MS[chart["interval"]]
    candles = []
    for (stamp, *prices), volume in zip(rows, volumes, strict=True):
        opened = round(_instant(stamp).timestamp() * 1000)
        # Preserve integer vs float spelling when chart_replay rebuilds the CSV.
        values = (int(p) if p.isdecimal() else float(p) for p in prices)
        # Only the two maxima survive export. Check snapshot bounds, never infer
        # an individual bar's original availability or supply it to Backtrader.
        candles.append(Candle(
            symbol=chart["symbol"], interval=chart["interval"],
            open_ms=opened, close_ms=opened + period - 1, closed=True,
            volume=volume, **dict(zip(PRICES, values, strict=True)),
            as_of_ms=chart["as_of_ms"], received_ms=chart["received_ms"],
        ))
    result = chart_replay(candles, settings)
    result["chart"]["ohlc_csv"] = text
    return result


def _verify(args) -> dict:
    raw = _read(args.input, MAX_BYTES)
    document = _read(args.report, MAX_REPORT_BYTES)
    digest = sha256(document).hexdigest()
    if args.report_sha256 is not None and args.report_sha256.lower() != digest:
        raise _Mismatch("报告文件与另存的 SHA-256 不一致")
    saved = json.loads(document.decode(), object_pairs_hook=_unique,
                       parse_float=_number, parse_constant=_number)
    if saved["input_sha256"] != sha256(raw).hexdigest():
        raise _Mismatch("CSV 字节与报告中的 SHA-256 不一致")
    settings = Settings(**saved["settings"])
    if "chart" in saved and saved["schema"] == "quantos.ohlc.v1":
        try:
            kind, result = "chart", _chart(raw, settings, saved["chart"])
        except ValueError:
            raise _Mismatch("图表无法重现，请检查 K 线时间、零量成交及回测条件") from None
    elif args.require_chart:
        raise _Mismatch("缺少完整的图表下载信息")
    elif saved["schema"] == "quantos.ohlc.v1":
        kind, result = "ohlc", replay(raw, settings)
    elif saved["schema"] == "quantos.costs.v1":
        kind, result = "costs", compare_costs(raw, settings)
    else:
        raise _Mismatch("不支持该报告格式")
    if not _same(result, saved):
        raise _Mismatch("报告与重算结果不一致，请核对版本、参数和完整账目")
    return {
        "reproduced": True,
        "kind": kind,
        "report_sha256": digest,
        "report_digest_checked": args.report_sha256 is not None,
        "source_verified": False,
        "volume_check": "report_only" if kind == "chart" else "input_if_present",
        "zero_volume_count": result.get("chart", {}).get("zero_volume_count"),
        "run_status": result.get("status", "complete"),
        "failed_cases": [c["id"] for c in result.get("cases", []) if c["status"] == "failed"],
        **{key: result[key] for key in (
            "input_sha256", "engine", "engine_version", "adapter_version", "mode",
            "availability", "execution", "terminal", "settings",
        )},
    }


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # An argparse diagnostic may include an unrecognised path or digest.
        self.exit(2, "请检查参数及重复选项，使用 --help 查看用法\n")


def main(argv=None):
    parser = _Parser(description="离线重算历史回测，无法独立核实行情来源", allow_abbrev=False)
    parser.add_argument("--input", required=True, type=Path, action="append", help="原始 CSV")
    parser.add_argument("--report", required=True, type=Path, action="append", help="回测报告 JSON")
    parser.add_argument("--report-sha256", action="append", help="独立保存的报告 SHA-256")
    parser.add_argument("--require-chart", action="count", help="强制检查图表及成交量")
    args = parser.parse_args(argv)
    for key, values in vars(args).items():
        if isinstance(values, list):
            if len(values) != 1:
                parser.error("duplicate option")
            setattr(args, key, values[0])
    if args.require_chart not in (None, 1):
        parser.error("duplicate option")
    try:
        summary = _verify(args)
    except _Mismatch as exc:
        parser.exit(2, f"{exc}\n")
    except (OSError, ValueError, TypeError, ArithmeticError, LookupError, RuntimeError, csv.Error):
        parser.exit(2, "无法核对，请检查输入、报告、时钟及 Backtrader 安装\n")
    print(json.dumps(summary, allow_nan=False))
    if summary["run_status"] != "complete":
        parser.exit(1)


if __name__ == "__main__":
    main()
