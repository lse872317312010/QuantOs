"""Input and result contract for isolated, single-instrument historical replay."""

import csv
import hashlib
import io
import math
import re
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime

from quantos.time import as_utc

MAX_BYTES = 4 * 1024 * 1024
MAX_ROWS = 20_000
PRICES = ("open", "high", "low", "close")


@dataclass(frozen=True, slots=True)
class Settings:
    strategy: str = "sma"
    fast: int = 5
    slow: int = 15
    cash: float = 10000
    units: int = 50
    fee_bps: float = 5
    slip_bps: float = 2

    def __post_init__(self):
        if self.strategy not in ("sma", "target"):
            raise ValueError("策略须为 sma 或 target")
        if type(self.units) is not int or not 1 <= self.units <= 1_000_000:
            raise ValueError("持仓数量须为 1 到 1000000 的整数")
        if not (type(self.fast) is type(self.slow) is int and 1 <= self.fast < self.slow <= 500):
            raise ValueError("均线周期须满足 1 ≤ 短期 < 长期 ≤ 500，且为整数")
        for value, low, high, name in (
            (self.cash, 1, 1e12, "初始资金"),
            (self.fee_bps, 0, 1000, "单边费率"),
            (self.slip_bps, 0, 1000, "单边滑点"),
        ):
            if type(value) not in (float, int) or not low <= value <= high:
                raise ValueError(f"{name}须在 {low} 到 {high} 之间")


@dataclass(frozen=True, slots=True)
class Bar:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    target: int | None


def _instant(text: str) -> datetime:
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}"
        r"(:[0-9]{2}(\.[0-9]{1,6})?)?(Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
        text,
    ):
        raise ValueError("时间须为带时区的 ISO 8601 格式，精度至毫秒")
    try:
        stamp = as_utc(datetime.fromisoformat(text))
    except (ValueError, OverflowError) as exc:
        raise ValueError("时间须为带时区的 ISO 8601 格式") from exc
    if stamp.microsecond % 1000:
        raise ValueError("仅支持毫秒或更粗精度")
    return stamp


def _bars(raw: bytes, config: Settings) -> tuple[list[Bar], bool]:
    if len(raw) > MAX_BYTES:
        raise ValueError("CSV 超过 4 MiB")
    reader = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    fields = [c.strip().lower() for c in next(reader, [])]
    required = {"timestamp", *PRICES}
    if config.strategy == "target":
        required.add("target")
    allowed = required | {"volume", "available_at", "target"}
    if not required <= set(fields) <= allowed or len(set(fields)) != len(fields):
        raise ValueError("请检查表头、重复列和多余列。必需列为 " + ", ".join(sorted(required)))
    bars = []
    ready = None
    now = datetime.now(UTC)
    for values in reader:
        if len(bars) == MAX_ROWS:
            raise ValueError(f"最多支持 {MAX_ROWS} 行行情")
        try:
            if len(values) != len(fields):
                raise ValueError("列数与表头不一致")
            row = dict(zip(fields, values, strict=True))
            ts = _instant(row["timestamp"])
            if bars and ts <= bars[-1].timestamp:
                raise ValueError("开盘时间须按 UTC 严格递增，不能重复")
            if ready is not None and ready >= ts:
                raise ValueError("上一行数据或信号未在本次开盘前可用")
            ready = _instant(row["available_at"]) if "available_at" in row else None
            if ts > now or (ready is not None and not ts <= ready <= now):
                raise ValueError("时间晚于当前，或可用时间早于开盘")
            o, h, low, c = (float(row[key]) for key in PRICES)
            if not (1e-12 <= low <= o <= h <= 1e12 and low <= c <= h):
                raise ValueError("OHLC 价格无效，须为正数且开收盘均在高低价之间")
            if "volume" in row:
                volume = float(row["volume"])
                if not math.isfinite(volume) or volume <= 0:
                    raise ValueError("含成交量时须为有限正数")
            target = row.get("target")
            if target is not None and target not in ("0", "1"):
                raise ValueError("target 必须为 0 或 1")
            bars.append(Bar(ts, o, h, low, c, int(target) if target is not None else None))
        except ValueError as exc:
            raise ValueError(f"CSV 第 {reader.line_num} 行无效，{exc}") from exc
    minimum = config.slow + 1 if config.strategy == "sma" else 2
    if len(bars) < minimum:
        raise ValueError(f"当前策略至少需要 {minimum} 根 K 线")
    return bars, "available_at" in fields


def _prepare(raw: bytes, settings: Settings) -> tuple[list[Bar], dict]:
    try:
        bars, checked = _bars(raw, settings)
    except (UnicodeError, csv.Error) as exc:
        raise ValueError("请使用 UTF-8 编码的逗号分隔 CSV") from exc
    try:
        from ._backtrader import ENGINE_VERSION
    except ModuleNotFoundError as exc:
        if exc.name != "backtrader":
            raise
        raise RuntimeError("请先安装回测依赖 pip install -e '.[backtest]'") from exc
    return bars, {
        "mode": "historical_exploration",
        "adapter_version": "1.0.0",
        "engine": "backtrader",
        "engine_version": ENGINE_VERSION,
        "input_sha256": hashlib.sha256(raw).hexdigest(),
        "availability": "checked" if checked else "assumed_before_next_open",
        "execution": "next_open_fixed_adverse_slippage",
        "terminal": "mark_to_last_close",
    }


def _run(bars: list[Bar], metadata: dict, settings: Settings) -> dict:
    from ._backtrader import simulate

    return {
        "schema": "quantos.ohlc.v1",
        **metadata,
        "settings": asdict(settings),
        "timestamps": [bar.timestamp.isoformat() for bar in bars],
        "strategy": simulate(bars, settings, settings.strategy),
        "benchmark": simulate(bars, settings, "hold"),
    }


def replay(raw: bytes, settings: Settings = Settings()) -> dict:
    """Run both portfolios on the very same input. No filesystem or network I/O."""
    bars, metadata = _prepare(raw, settings)
    return _run(bars, metadata, settings)


def compare_costs(raw: bytes, settings: Settings = Settings()) -> dict:
    """Freeze one validated input. Keep rejected scenarios visible alongside successful runs."""
    bars, metadata = _prepare(raw, settings)
    cases = []
    for name, factor in (("zero", 0), ("configured", 1), ("double", 2)):
        fees = {"fee_bps": settings.fee_bps * factor, "slip_bps": settings.slip_bps * factor}
        case = {"id": name, "multiplier": factor, **fees}
        try:
            config = replace(settings, **fees)
            report = _run(bars, metadata, config)
        except ValueError as exc:
            cases.append({**case, "status": "failed", "error": str(exc)})
        else:
            cases.append({**case, "status": "complete", "report": report})
    statuses = {case["status"] for case in cases}
    return {
        "schema": "quantos.costs.v1",
        **metadata,
        "settings": asdict(settings),
        "status": statuses.pop() if len(statuses) == 1 else "partial",
        "cases": cases,
    }
