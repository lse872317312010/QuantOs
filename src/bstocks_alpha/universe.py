"""Dynamic bStocks discovery using Binance official Spot metadata."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from binance_common.errors import Error as BinanceError
from binance_sdk_spot.spot import Spot

from .binance_market import exchange_info, reference_price_calculation


@dataclass(frozen=True, slots=True)
class BStockInstrument:
    symbol: str
    base_asset: str
    quote_asset: str
    status: str
    external_calculation_id: int | None

    @property
    def inferred_underlying_ticker(self) -> str:
        """Infer ticker from Binance naming convention; not authoritative metadata."""
        return self.base_asset.removesuffix("B")


def _candidate_symbols(
    payload: dict[str, Any],
    *,
    quote_asset: str = "USDT",
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for item in payload.get("symbols", []):
        base = str(item.get("baseAsset", ""))
        if (
            item.get("status") == "TRADING"
            and item.get("quoteAsset") == quote_asset
            and base.endswith("B")
        ):
            candidates.append(item)
    return candidates


def normalize_symbols(symbols: set[str] | None) -> set[str] | None:
    """Only omission selects the full universe. An empty filter is never an opt-in."""
    if symbols is None:
        return None
    if not symbols or any(not isinstance(s, str) or not s.strip() for s in symbols):
        raise ValueError("symbols must contain nonempty names")
    return {s.strip().upper() for s in symbols}


def discover_bstocks(
    client: Spot | None = None,
    *,
    quote_asset: str = "USDT",
    symbols: set[str] | None = None,
) -> list[BStockInstrument]:
    """Discover current Binance bStocks Spot pairs without a static allowlist."""
    symbols = normalize_symbols(symbols)
    if symbols is not None and len(symbols) == 1:
        info = exchange_info(symbol=next(iter(symbols)), client=client)
    else:
        info = exchange_info(client=client, symbol_status="TRADING")
    instruments: list[BStockInstrument] = []
    seen: set[str] = set()

    for item in _candidate_symbols(info, quote_asset=quote_asset):
        symbol = item.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            continue
        if symbols is not None and symbol not in symbols:
            continue
        if symbol in seen:
            raise ValueError("duplicate symbol in exchange metadata")
        seen.add(symbol)
        try:
            calculation = reference_price_calculation(symbol, client=client)
        except BinanceError:
            if symbols is not None:
                raise
            continue

        if calculation.get("symbol") != symbol or calculation.get("calculationType") != "EXTERNAL":
            continue

        instruments.append(
            BStockInstrument(
                symbol=symbol,
                base_asset=str(item["baseAsset"]),
                quote_asset=str(item["quoteAsset"]),
                status=str(item["status"]),
                external_calculation_id=calculation.get("externalCalculationId"),
            )
        )

    return sorted(instruments, key=lambda item: item.symbol)
