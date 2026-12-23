"""Reference-basis snapshot collection."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from binance_common.errors import Error as BinanceError
from binance_sdk_spot.spot import Spot

from .binance_market import book_tickers, reference_price
from .features.basis import book_prices, quote_basis
from .universe import BStockInstrument

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _epoch_ms(received: datetime) -> int:
    return (received - _EPOCH) // timedelta(milliseconds=1)


@dataclass(frozen=True, slots=True)
class BasisObservation:
    observed_at_utc: str
    observed_timestamp_ms: int
    symbol: str
    base_asset: str
    inferred_underlying_ticker: str
    bid: float
    ask: float
    mid: float
    spread_bps: float
    reference_price: float
    reference_timestamp_ms: int
    reference_lag_ms: int
    basis_bps: float
    long_convergence_bps: float
    short_convergence_bps: float
    gross_convergence_edge_bps: float
    external_calculation_id: int | None
    book_age_ms: int = 0
    reference_receive_age_ms: int = 0
    book_update_id: int | None = None
    available_timestamp_ms: int | None = None


@dataclass(frozen=True, slots=True)
class SnapshotFailure:
    symbol: str
    error: str


@dataclass(frozen=True, slots=True)
class BasisSnapshotBatch:
    observations: tuple[BasisObservation, ...]
    failures: tuple[SnapshotFailure, ...]


def _observation(
    instrument: BStockInstrument,
    ticker: dict,
    reference: dict,
    *,
    observed_at_utc: str,
    observed_timestamp_ms: int,
    book_age_ms: int = 0,
    reference_receive_age_ms: int = 0,
    book_update_id: int | None = None,
) -> BasisObservation:
    for payload in (ticker, reference):
        # REST can omit the symbol on a requested reference. WSS pairs by symbol upstream.
        if "symbol" in payload and payload["symbol"] != instrument.symbol:
            raise ValueError("quote symbol does not match requested instrument")
    quote = quote_basis(ticker["bidPrice"], ticker["askPrice"], reference["referencePrice"])
    timestamp = reference["timestamp"]
    if isinstance(timestamp, str) and timestamp.isascii() and timestamp.isdecimal():
        timestamp = int(timestamp)
    if type(timestamp) is not int or timestamp < 0:
        raise ValueError("invalid reference timestamp")
    # A later sampling time cannot make a future event valid at receipt.
    reference_lag_ms = observed_timestamp_ms - timestamp
    if not 0 <= reference_receive_age_ms <= reference_lag_ms:
        raise ValueError("reference timestamp conflicts with receipt")

    return BasisObservation(
        observed_at_utc=observed_at_utc,
        observed_timestamp_ms=observed_timestamp_ms,
        symbol=instrument.symbol,
        base_asset=instrument.base_asset,
        inferred_underlying_ticker=instrument.inferred_underlying_ticker,
        bid=quote.bid,
        ask=quote.ask,
        mid=quote.mid,
        spread_bps=quote.spread_bps,
        reference_price=quote.reference,
        reference_timestamp_ms=timestamp,
        reference_lag_ms=reference_lag_ms,
        basis_bps=quote.basis_bps,
        long_convergence_bps=quote.long_edge_bps,
        short_convergence_bps=quote.short_edge_bps,
        gross_convergence_edge_bps=max(quote.long_edge_bps, quote.short_edge_bps),
        external_calculation_id=instrument.external_calculation_id,
        book_age_ms=book_age_ms,
        reference_receive_age_ms=reference_receive_age_ms,
        book_update_id=book_update_id,
        available_timestamp_ms=observed_timestamp_ms,
    )


def collect_basis_snapshot(
    instruments: Iterable[BStockInstrument],
    client: Spot | None = None,
) -> BasisSnapshotBatch:
    """Collect one cross-sectional bStocks basis snapshot from official Binance data."""
    instrument_list = list(instruments)
    wanted = {item.symbol for item in instrument_list}
    records = book_tickers(client=client)
    last_receipt = datetime.now(UTC)
    book_received_ms = _epoch_ms(last_receipt)
    tickers: dict[str, tuple[float, float]] = {}
    rejected: dict[str, str] = {}
    for item in records:
        symbol = item.get("symbol") if isinstance(item, dict) else None
        if not isinstance(symbol, str) or symbol not in wanted:
            continue
        try:
            prices = book_prices(item.get("bidPrice"), item.get("askPrice"))
        except (TypeError, ValueError):
            rejected[symbol] = "invalid book ticker"
            continue
        # REST does not provide an ordering key for two books in one response.
        if tickers.setdefault(symbol, prices) != prices:
            rejected.setdefault(symbol, "conflicting book tickers")
    observations: list[BasisObservation] = []
    failures: list[SnapshotFailure] = []

    for instrument in instrument_list:
        if instrument.symbol in rejected:
            failures.append(SnapshotFailure(instrument.symbol, rejected[instrument.symbol]))
            continue
        ticker = tickers.get(instrument.symbol)
        if ticker is None:
            failures.append(SnapshotFailure(instrument.symbol, "book ticker unavailable"))
            continue

        try:
            ref = reference_price(instrument.symbol, client=client)
            observed = datetime.now(UTC)
            if observed < last_receipt:
                raise ValueError("receiver clock moved backwards during snapshot")
            last_receipt = observed
            observed_timestamp_ms = _epoch_ms(observed)
            observations.append(
                _observation(
                    instrument,
                    {"bidPrice": ticker[0], "askPrice": ticker[1]},
                    ref,
                    observed_at_utc=observed.isoformat(),
                    observed_timestamp_ms=observed_timestamp_ms,
                    book_age_ms=observed_timestamp_ms - book_received_ms,
                )
            )
        except (BinanceError, KeyError, TypeError, ValueError) as exc:
            failures.append(SnapshotFailure(instrument.symbol, str(exc)))

    return BasisSnapshotBatch(tuple(observations), tuple(failures))
