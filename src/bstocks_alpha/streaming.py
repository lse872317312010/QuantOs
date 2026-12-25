"""Continuous bStocks basis collection using Binance official WebSocket Streams."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import time
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from binance_sdk_spot.spot import (
    SPOT_WS_STREAMS_PROD_URL,
    ConfigurationWebSocketStreams,
    Spot,
)

from quantos.time import DEFAULT_STALE_AFTER_INTERVALS

from .binance_market import public_spot_client
from .capture_time import PAIRED_EXPECTED_INTERVAL_S
from .dataset import append_snapshot_csv
from .scanner import summarize
from .snapshot import BasisObservation, _observation
from .universe import BStockInstrument, discover_bstocks, normalize_symbols

MAX_STREAMS_PER_CONNECTION = 1024
DEFAULT_SUBSCRIPTION_DELAY_SECONDS = 0.30
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
STALE_AFTER_US = PAIRED_EXPECTED_INTERVAL_S * DEFAULT_STALE_AFTER_INTERVALS * 1_000_000


@dataclass(frozen=True, slots=True)
class StreamReceipt:
    """Last sample and cumulative session counts for one symbol. Never includes prices."""

    symbol: str
    observed_at_utc: str | None = None
    state: str = "NO_SAMPLE"
    written: bool = False
    rows_written: int = 0
    fresh_rows: int = 0
    book_accepted: int = 0
    reference_accepted: int = 0
    book_age_us: int | None = None
    reference_receive_age_us: int | None = None
    reference_lag_us: int | None = None

    def emit(self, label: str) -> None:
        print(label + "=" + json.dumps(asdict(self), separators=(",", ":"), sort_keys=True),
              flush=True)


@dataclass(frozen=True, slots=True)
class _BookState:
    bid: float
    ask: float
    update_id: int | None
    received_timestamp_ms: int


@dataclass(frozen=True, slots=True)
class _ReferenceState:
    price: float | None
    valid_timestamp_ms: int
    received_timestamp_ms: int


def _sequence(value: Any) -> int:
    """Only store keys that survive the signed BIGINT capture and research paths."""
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is int and 0 <= value < 2**63:
        return value
    raise ValueError("invalid sequence key")


def _record_receipt(clocks: dict[str, int], symbol: str, received: int) -> bool:
    """Track local time even for rejected payloads, separately from quote freshness."""
    if type(received) is not int or not 0 <= received < 2**63:
        raise ValueError("invalid receipt time")
    if received < clocks.get(symbol, 0):
        return False
    clocks[symbol] = received
    return True


def _price(value: Any) -> float:
    if isinstance(value, bool):
        raise TypeError("invalid price")
    price = float(value)
    if not math.isfinite(price) or price <= 0:
        raise ValueError("invalid price")
    return price


class LiveBasisState:
    """Pair the latest official bookTicker and referencePrice events per symbol."""

    def __init__(self) -> None:
        self._books: dict[str, _BookState] = {}
        self._references: dict[str, _ReferenceState] = {}
        self._book_clocks: dict[str, int] = {}
        self._reference_clocks: dict[str, int] = {}
        self._last_sample: dict[str, datetime] = {}
        self._book_counts: Counter[str] = Counter()
        self._reference_counts: Counter[str] = Counter()
        self._accepted_books: Counter[str] = Counter()
        self._accepted_references: Counter[str] = Counter()

    @staticmethod
    def _now_ms() -> int:
        return time.time_ns() // 1_000_000

    def on_book(
        self,
        data: Any,
        received_timestamp_ms: int | None = None,
        *,
        expected_symbol: str | None = None,
    ) -> None:
        result = self._apply_book(data, received_timestamp_ms, expected_symbol)
        self._book_counts[result] += 1

    def _apply_book(
        self, data: Any, received_timestamp_ms: int | None, expected_symbol: str | None
    ) -> str:
        received = self._now_ms() if received_timestamp_ms is None else received_timestamp_ms
        symbol = getattr(data, "s", None)
        bid = getattr(data, "b", None)
        ask = getattr(data, "a", None)
        if not isinstance(symbol, str) or not symbol.strip():
            return "missing_field"
        key = symbol.upper()
        if expected_symbol is not None and key != expected_symbol.upper():
            return "symbol_mismatch"
        update_id = getattr(data, "u", None)
        try:
            in_order = _record_receipt(self._book_clocks, key, received)
            if bid is None or ask is None:
                return "missing_field"
            bid, ask = _price(bid), _price(ask)
            if update_id is not None:
                update_id = _sequence(update_id)
        except (ValueError, TypeError, OverflowError):
            return "invalid_value"
        # Snapshot midpoints use (bid + ask) / 2. Reject overflow before
        # consuming the update ID, independently of the current reference.
        if ask < bid or not math.isfinite(bid + ask):
            return "invalid_value"
        if not in_order:
            return "clock_rollback"

        previous = self._books.get(key)
        if previous is not None and previous.update_id is not None:
            if update_id is None:
                return "missing_update_id"
            if update_id < previous.update_id:
                return "out_of_order"
            if update_id == previous.update_id:
                return "duplicate" if (bid, ask) == (previous.bid, previous.ask) else "conflict"
        self._books[key] = _BookState(bid, ask, update_id, received)
        self._accepted_books[key] += 1
        return "accepted"

    def on_reference(
        self,
        data: Any,
        received_timestamp_ms: int | None = None,
        *,
        expected_symbol: str | None = None,
    ) -> None:
        result = self._apply_reference(data, received_timestamp_ms, expected_symbol)
        self._reference_counts[result] += 1

    def _apply_reference(
        self, data: Any, received_timestamp_ms: int | None, expected_symbol: str | None
    ) -> str:
        received = self._now_ms() if received_timestamp_ms is None else received_timestamp_ms
        symbol = getattr(data, "s", None)
        price = getattr(data, "r", None)
        valid_at = getattr(data, "t", None)
        if not isinstance(symbol, str) or not symbol.strip():
            return "missing_field"
        key = symbol.upper()
        if expected_symbol is not None and key != expected_symbol.upper():
            return "symbol_mismatch"
        try:
            in_order = _record_receipt(self._reference_clocks, key, received)
            if valid_at is None:
                return "missing_field"
            if price is None:
                # SDK models default omitted fields to None. Only an explicit
                # null means there is no reference price at this event time.
                if not hasattr(data, "r") or "r" not in getattr(data, "model_fields_set", ("r",)):
                    return "missing_field"
            else:
                price = _price(price)
            valid_at = _sequence(valid_at)
        except (ValueError, TypeError, OverflowError):
            return "invalid_value"
        if valid_at > received:
            return "future_timestamp"
        if not in_order:
            return "clock_rollback"
        previous = self._references.get(key)
        if previous is not None:
            if valid_at < previous.valid_timestamp_ms:
                return "out_of_order"
            if valid_at == previous.valid_timestamp_ms:
                return "duplicate" if price == previous.price else "conflict"
        # Keep the time of an unavailable reference so a late price cannot revive it.
        self._references[key] = _ReferenceState(price, valid_at, received)
        if price is None:
            return "unavailable"
        self._accepted_references[key] += 1
        return "accepted"

    def receipt(
        self, previous: StreamReceipt, observed: datetime, *, written: bool,
    ) -> StreamReceipt:
        """Summarize the completed append before allowing another SDK callback."""
        key = previous.symbol
        book, ref = self._books.get(key), self._references.get(key)
        us = (observed - EPOCH) // timedelta(microseconds=1)
        book_age = us - book.received_timestamp_ms * 1000 if book else None
        ref_age = us - ref.received_timestamp_ms * 1000 if ref else None
        lag = us - ref.valid_timestamp_ms * 1000 if ref else None
        if self._last_sample.get(key) != observed:
            state = "CLOCK_ROLLBACK"
        elif ref is not None and ref.price is None:
            state = "REFERENCE_UNAVAILABLE"
        elif book_age is None:
            state = "MISSING_BOTH" if ref is None else "MISSING_BOOK"
        elif lag is None:
            state = "MISSING_REFERENCE"
        elif not written:
            state = "NOT_WRITTEN"
        else:
            # Use the two clocks replayed by the catalog, not the local arrival
            # of a late reference. The sample can have sub-millisecond precision.
            state = "STALE" if max(book_age, lag) > STALE_AFTER_US else "FRESH"
        return StreamReceipt(
            symbol=key, observed_at_utc=observed.astimezone(UTC).isoformat(),
            state=state, written=written, rows_written=previous.rows_written + written,
            fresh_rows=previous.fresh_rows + (state == "FRESH"),
            book_accepted=self._accepted_books[key], reference_accepted=self._accepted_references[key],
            book_age_us=book_age, reference_receive_age_us=ref_age, reference_lag_us=lag,
        )

    def report_quality(self) -> None:
        """Emit non-overlapping SDK callback counts without retaining raw events."""
        if not self._book_counts and not self._reference_counts:
            return
        report = {
            "observed_at_utc": datetime.now(UTC).isoformat(),
            "book": self._book_counts,
            "reference": self._reference_counts,
        }
        print("ws_quality=" + json.dumps(report, separators=(",", ":"), sort_keys=True), flush=True)
        self._book_counts.clear()
        self._reference_counts.clear()

    def observations(
        self,
        instruments: list[BStockInstrument],
        *,
        observed: datetime | None = None,
    ) -> list[BasisObservation]:
        sampled_at = observed or datetime.now(UTC)
        if sampled_at.utcoffset() is None:
            raise ValueError("sample time must be timezone-aware")
        sampled_at = sampled_at.astimezone(UTC)
        observed_timestamp_ms = (sampled_at - EPOCH) // timedelta(milliseconds=1)
        observations: list[BasisObservation] = []

        for instrument in instruments:
            key = instrument.symbol
            if observed_timestamp_ms < max(
                self._book_clocks.get(key, 0), self._reference_clocks.get(key, 0)
            ):
                continue
            if sampled_at < self._last_sample.get(key, sampled_at):
                continue
            # Even a missing side cannot arrive retroactively after a sample attempt.
            # Advance both clock floors without touching the accepted quote times.
            self._book_clocks[key] = self._reference_clocks[key] = observed_timestamp_ms
            self._last_sample[key] = sampled_at
            book = self._books.get(key)
            reference = self._references.get(key)
            if book is None or reference is None or reference.price is None:
                continue

            try:
                observations.append(
                    _observation(
                        instrument,
                        {"bidPrice": book.bid, "askPrice": book.ask},
                        {
                            "referencePrice": reference.price,
                            "timestamp": reference.valid_timestamp_ms,
                        },
                        observed_at_utc=sampled_at.isoformat(),
                        observed_timestamp_ms=observed_timestamp_ms,
                        book_age_ms=observed_timestamp_ms - book.received_timestamp_ms,
                        reference_receive_age_ms=observed_timestamp_ms - reference.received_timestamp_ms,
                        book_update_id=book.update_id,
                    )
                )
            except (TypeError, ValueError):
                continue

        return observations


def _select_instruments(
    instruments: list[BStockInstrument],
    symbols: set[str] | None,
) -> list[BStockInstrument]:
    if symbols is not None:
        instruments = [item for item in instruments if item.symbol in symbols]
        missing = symbols - {item.symbol for item in instruments}
        if missing:
            raise ValueError(f"Requested symbols are not discovered bStocks: {sorted(missing)}")
    if not instruments:
        raise ValueError("No eligible bStocks discovered")
    return instruments


def _transport_event(event: str, connection_id: str, *_payload: Any) -> None:
    print(
        f"ws_event={event} observed_at_utc={datetime.now(UTC).isoformat()} "
        f"connection_id={connection_id}",
        flush=True,
    )


def _ws_proxy_from_env() -> dict[str, str | int]:
    """Read an explicitly selected HTTP(S) gateway for the official SDK."""
    raw = os.environ.get("WSS_PROXY", "")
    error = "WSS_PROXY must be an HTTP(S) proxy origin without credentials"
    try:
        proxy = urlsplit(raw)
        host, port = proxy.hostname, proxy.port
    except ValueError:
        # URL and port parsing errors can contain the original input.
        raise ValueError(error) from None
    if (proxy.scheme not in {"http", "https"} or not host or port == 0
            or proxy.username is not None or proxy.password is not None
            or proxy.path not in {"", "/"} or any(c in raw for c in "\\?#")
            or any(c.isspace() or not c.isprintable() for c in raw)):
        raise ValueError(error)
    host = f"[{host}]" if ":" in host else host
    # urlsplit accepts empty ports and may ignore text after an IPv6 literal.
    authority_host = proxy.netloc if port is None else proxy.netloc.rsplit(":", 1)[0]
    if authority_host.lower() != host.lower():
        raise ValueError(error)
    return {
        "protocol": proxy.scheme,
        "host": host,
        "port": port if port is not None else (443 if proxy.scheme == "https" else 80),
    }


async def _close_streams(streams: Any) -> None:
    """Finish closing the SDK session before propagating caller cancellation."""
    try:
        _transport_event("cleanup_requested", "-")
    finally:
        # The SDK removes the socket from its pool and closes the HTTP session
        # only after the peer's close handshake. Do not abandon that work.
        closing = asyncio.create_task(streams.close_connection(close_session=True))
        cancelled = None
        while not closing.done():
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError as exc:
                cancelled = exc
        closing.result()
        if cancelled is not None:
            raise cancelled


async def collect_stream(
    *,
    csv_path: str,
    quote_asset: str = "USDT",
    symbols: set[str] | None = None,
    duration_seconds: float = 300.0,
    discovery_timeout_ms: int | None = None,
    use_wss_proxy: bool = False,
    sample_seconds: float = 1.0,
    subscription_delay_seconds: float = DEFAULT_SUBSCRIPTION_DELAY_SECONDS,
    report_receipts: bool = False,
) -> list[StreamReceipt]:
    """Collect snapshots and return the last sample of each symbol after clean shutdown."""
    if discovery_timeout_ms is not None and (
        type(discovery_timeout_ms) is not int or discovery_timeout_ms <= 0
    ):
        raise ValueError("discovery_timeout_ms must be a positive integer")
    if not math.isfinite(duration_seconds):
        raise ValueError("duration_seconds must be finite")
    if not math.isfinite(sample_seconds) or sample_seconds <= 0:
        raise ValueError("sample_seconds must be finite and positive")
    if not math.isfinite(subscription_delay_seconds) or subscription_delay_seconds < 0.25:
        raise ValueError("subscription_delay_seconds must be >= 0.25 to respect stream controls")

    ws_proxy = _ws_proxy_from_env() if use_wss_proxy else None
    requested = normalize_symbols(symbols)
    if requested is not None and len(requested) * 2 > MAX_STREAMS_PER_CONNECTION:
        raise ValueError("Requested symbols exceed Binance single-connection limit")
    print(f"discovery_started observed_at_utc={datetime.now(UTC).isoformat()}", flush=True)
    try:
        instruments = discover_bstocks(
            client=public_spot_client(timeout_ms=discovery_timeout_ms),
            quote_asset=quote_asset,
            symbols=requested,
        )
        instruments = _select_instruments(instruments, requested)
    except Exception as exc:
        print(f"discovery_failed observed_at_utc={datetime.now(UTC).isoformat()} "
              f"error_type={type(exc).__name__}", flush=True)
        raise
    stream_count = len(instruments) * 2
    if stream_count > MAX_STREAMS_PER_CONNECTION:
        raise ValueError(
            f"{stream_count} streams exceed Binance single-connection limit "
            f"{MAX_STREAMS_PER_CONNECTION}"
        )

    ws_config = ConfigurationWebSocketStreams(
        stream_url=os.getenv("STREAM_URL", SPOT_WS_STREAMS_PROD_URL), proxy=ws_proxy
    )
    client = Spot(config_ws_streams=ws_config)
    handles: list[Any] = []
    state = LiveBasisState()

    streams = client.websocket_streams
    # The generated market subscriptions select the empty URL path in SDK 14.
    if hasattr(streams, "url_paths") and streams.url_paths is None:
        streams.url_paths = [""]
    loop = asyncio.get_running_loop()
    interrupted: asyncio.Future[str] = loop.create_future()
    opened: set[str] = set()
    forwarding_events = True

    def report_event(event: str, connection_id: str, *_payload: Any) -> None:
        if not forwarding_events:
            return
        # The SDK can suppress close while it replaces a socket. Our subscription
        # check and cached quotes belong to the original connection only.
        if event == "open":
            opened.add(connection_id)
        if event in ("close", "reconnect") and not interrupted.done():
            interrupted.set_result(event)
        _transport_event(event, connection_id)

    def check_connection() -> None:
        if interrupted.done():
            if interrupted.result() == "reconnect":
                raise ConnectionError("WebSocket reconnect requires a new collection")
            raise ConnectionError("WebSocket closed during collection")

    try:
        _transport_event("connect_requested", "-")
        try:
            connection = await streams.create_connection()
        except Exception:
            _transport_event("connect_failed", "-")
            raise
        if connection is None:
            _transport_event("connect_failed", "-")
            raise ConnectionError("WebSocket connection could not be established")

        # SDK 14 and 15 replay open on registration for each already-open socket.
        # A listing alone cannot tell us about a later close or replacement.
        sockets = tuple(getattr(connection, "connections", None) or ())
        listen = getattr(connection, "on_connection", None)
        if callable(listen):
            for socket in sockets:
                for event in ("open", "ping", "pong", "reconnect", "error", "close"):
                    listen(event, partial(report_event, event, socket.id), socket)
        check_connection()
        if not sockets or any(socket.id not in opened for socket in sockets):
            _transport_event("callbacks_unavailable", "-")
            raise ConnectionError("WebSocket connection events unavailable")

        async def subscribe() -> None:
            expected = set()
            for instrument in instruments:
                symbol = instrument.symbol.lower()
                for request, suffix, callback in (
                    (connection.book_ticker, "bookTicker", state.on_book),
                    (connection.reference_price, "referencePrice", state.on_reference),
                ):
                    if interrupted.done():
                        return
                    stream = await request(symbol=symbol)
                    stream.on("message", partial(callback, expected_symbol=instrument.symbol))
                    handles.append(stream)
                    expected.add(f"{symbol}@{suffix}")
                    await asyncio.sleep(subscription_delay_seconds)

            # SDK handles confirm local registration only. Ask the server once.
            if interrupted.done():
                return
            error = "WebSocket subscription confirmation failed"
            try:
                listing = await connection.list_subscribe()
            except ValueError:
                raise ConnectionError(error) from None
            if not isinstance(listing, dict) or "error" in listing or "code" in listing:
                raise ConnectionError(error)
            active = listing.get("result")
            if (
                not expected
                or len(expected) != stream_count
                or not isinstance(active, list)
                or len(active) != stream_count
                or not all(isinstance(name, str) for name in active)
                or set(active) != expected
            ):
                raise ConnectionError(error)

        # An interruption can arrive during pacing or while awaiting the listing.
        startup = asyncio.create_task(subscribe())
        try:
            await asyncio.wait((startup, interrupted), return_when=asyncio.FIRST_COMPLETED)
        finally:
            startup.cancel()
            await asyncio.gather(startup, return_exceptions=True)
        check_connection()
        try:
            startup.result()
        except Exception:
            _transport_event("subscription_failed", "-")
            raise

        print(f"subscribed instruments={len(instruments)} streams={len(handles)}", flush=True)

        results = [StreamReceipt(item.symbol) for item in instruments]
        started = loop.time()
        deadline = None if duration_seconds <= 0 else started + duration_seconds
        period = max(sample_seconds, time.get_clock_info("monotonic").resolution)
        slot = 0

        while True:
            now = loop.time()
            if deadline is not None and now >= deadline:
                break
            # Keep the original phase across writes. Skip elapsed slots instead of
            # replaying cached quotes for sampling instants we missed.
            # Keep a just-completed write on the boundary despite float rounding.
            earliest = math.nextafter(now, -math.inf)
            slot = max(slot + 1, math.ceil((earliest - started) / period))
            due = started + slot * period
            # A decimal period can land one float below the end (e.g. 3 * 0.7).
            if deadline is not None and due >= math.nextafter(deadline, -math.inf):
                due = deadline
            while True:
                # Keep the interruption pending across timeouts, including early timer wakes.
                await asyncio.wait((interrupted,), timeout=max(0.0, due - now))
                check_connection()
                now = loop.time()
                if now >= due:
                    break
            state.report_quality()
            observed = datetime.now(UTC)
            # A late wake can land exactly on a later slot. This observation
            # already covers it, even if writing takes no measurable time.
            sampled = math.nextafter(loop.time(), math.inf)
            slot = max(slot, math.floor((sampled - started) / period))
            observations = state.observations(instruments, observed=observed)
            if append_snapshot_csv(observations, csv_path) != len(observations):
                raise OSError("incomplete CSV append")
            written = {row.symbol for row in observations}
            results = [
                state.receipt(item, observed, written=item.symbol in written) for item in results
            ]
            if report_receipts:
                for item in results:
                    item.emit("ws_receipt")
            summary = summarize(observations)
            print(
                f"sample={summary.count}/{len(instruments)} "
                f"mean_basis={summary.mean_basis_bps:.2f}bps "
                f"max_gross_edge={summary.max_gross_convergence_edge_bps:.2f}bps",
                flush=True,
            )
    finally:
        try:
            await _close_streams(streams)
        finally:
            # During SDK replacement, close can arrive in a later collection.
            forwarding_events = False
            state.report_quality()
    return results


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Collect Binance bStocks book/reference data via official WebSocket Streams"
    )
    parser.add_argument("--quote", default="USDT")
    parser.add_argument(
        "--symbols", action="append",
        help="Optional comma-separated subset, e.g. SPYBUSDT,NVDABUSDT",
    )
    parser.add_argument("--duration-seconds", type=float, default=300.0)
    parser.add_argument(
        "--check-receipts", action="store_true",
        help="Report each symbol per sample and require a fresh written pair at the final sample",
    )
    parser.add_argument("--use-wss-proxy", action="store_true",
                        help="Pass WSS_PROXY (HTTP(S) origin without credentials) to the SDK")
    parser.add_argument("--discovery-timeout-ms", type=int,
                        help="Per-request SDK REST timeout for instrument discovery (milliseconds)")
    parser.add_argument("--sample-seconds", type=float, default=1.0)
    parser.add_argument(
        "--subscription-delay-seconds",
        type=float,
        default=DEFAULT_SUBSCRIPTION_DELAY_SECONDS,
    )
    parser.add_argument("--csv", default="data/stream_basis.csv")
    return parser


def main() -> None:
    parser = _parser()
    args = parser.parse_args()
    if args.symbols and len(args.symbols) > 1:
        parser.error("pass all requested names in one comma-separated --symbols list")
    symbols = (
        {item.strip().upper() for item in args.symbols[0].split(",") if item.strip()}
        if args.symbols is not None
        else None
    )
    if symbols is not None and not symbols:
        parser.error("--symbols requires at least one symbol")
    results = asyncio.run(
        collect_stream(
            csv_path=args.csv,
            quote_asset=args.quote,
            symbols=symbols,
            duration_seconds=args.duration_seconds,
            discovery_timeout_ms=args.discovery_timeout_ms,
            use_wss_proxy=args.use_wss_proxy,
            sample_seconds=args.sample_seconds,
            subscription_delay_seconds=args.subscription_delay_seconds,
            report_receipts=args.check_receipts,
        )
    )
    for item in results:
        item.emit("ws_result")
    if not results or any(not item.rows_written for item in results):
        parser.exit(3, "no paired CSV rows for one or more symbols in this session\n")
    if args.check_receipts and any(item.state != "FRESH" for item in results):
        parser.exit(4, "last sample lacks a fresh written pair for one or more symbols\n")


if __name__ == "__main__":
    main()
