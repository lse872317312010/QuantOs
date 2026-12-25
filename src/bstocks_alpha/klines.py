"""Read-only Binance Spot UTC candles through the official public SDK."""

import asyncio
import re
import time
from collections.abc import AsyncIterator, Callable

from aiohttp import ClientSession, TraceConfig
from binance_common.errors import ClientError as BinanceClientError
from binance_common.utils import send_request
from binance_sdk_spot.rest_api.models import KlinesIntervalEnum
from binance_sdk_spot.spot import ConfigurationWebSocketStreams, Spot
from binance_sdk_spot.websocket_streams.models import KlineIntervalEnum, KlineResponse

from quantos.chart.candles import Candle, check_interval, check_series, check_symbol

from .binance_market import public_spot_client
from .streaming import _close_streams, _ws_proxy_from_env

# Binance sends PING every 20 s. The chart window handles its own UTC final deadline.
_STARTUP_SECONDS = 15
_TRANSPORT_SECONDS = 45


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _number(text: str) -> float:
    # Spot supplies decimal strings, including "0.00000000" on no-trade bars.
    if not isinstance(text, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text):
        raise ValueError("Binance K 线价格或成交量格式无效")
    return float(text)


def history(symbol: str, interval: str, limit: int) -> list[Candle]:
    """Fetch a contiguous REST window. Never promote an open bar by local time."""
    check_symbol(symbol)
    check_interval(interval)
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("Binance K 线数量须为 1 到 1000 的整数")
    api = public_spot_client(timeout_ms=6000).rest_api
    try:
        api.configuration.retries = 0  # The caller owns resync and retry budgets.
        # The SDK's generated time model retries with relaxed types, converting
        # bools and numeric strings into ints. Read the original JSON via the
        # SDK's unsigned common transport (Spot 14's send_request wrapper raises
        # TypeError) so a malformed clock cannot seal bars.
        clock = send_request(api._session, api.configuration, "GET", "/api/v3/time").data()
        cutoff = clock.get("serverTime") if isinstance(clock, dict) else None
        if type(cutoff) is not int or not 0 <= cutoff <= _now_ms():
            raise ValueError("Binance 服务器时间无效或本机时钟落后")
        # endTime bounds the *open* key even when this request crosses a rollover.
        rows = api.klines(
            symbol=symbol, interval=KlinesIntervalEnum(interval), end_time=cutoff, limit=limit,
        ).data()
        received = _now_ms()
    finally:
        # SDK 14/15 own a requests.Session but expose no public REST close method.
        api._session.close()

    if not isinstance(rows, list) or len(rows) > limit or received < cutoff:
        raise ValueError("Binance K 线历史响应无效")
    candles = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 12 or type(row[6]) is not int:
            raise ValueError("Binance K 线历史行格式无效")
        candles.append(Candle(
            symbol=symbol, interval=interval, open_ms=row[0], close_ms=row[6],
            open=_number(row[1]), high=_number(row[2]), low=_number(row[3]),
            close=_number(row[4]), volume=_number(row[5]),
            # Binance closeTime is inclusive. At equality the last ms is ongoing.
            closed=row[6] < cutoff, as_of_ms=cutoff, received_ms=received,
        ))
    check_series(candles)
    return candles


def _decode(message: KlineResponse, symbol: str, interval: str) -> Candle:
    received = _now_ms()
    if (
        not isinstance(message, KlineResponse) or message.e != "kline" or message.s != symbol
        or message.k is None or message.k.s != symbol or message.k.i != interval
        or type(message.E) is not int or message.E > received
    ):
        raise ValueError("Binance K 线事件、交易对、周期或时间无效")
    k = message.k
    return Candle(
        symbol=symbol, interval=interval, open_ms=k.t, close_ms=k.T,
        open=_number(k.o), high=_number(k.h), low=_number(k.l),
        close=_number(k.c), volume=_number(k.v), closed=k.x,
        as_of_ms=message.E, received_ms=received,
    )


async def _guard(operation, stopped: asyncio.Future[Exception]):
    """A disconnect invalidates buffered events and pending subscription replies."""
    task = asyncio.create_task(operation)
    try:
        await asyncio.wait((task, stopped), return_when=asyncio.FIRST_COMPLETED)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    if stopped.done():
        raise stopped.result()
    return task.result()


async def updates(
    symbol: str, interval: str, *, use_wss_proxy: bool = False,
    on_stop: Callable[[], None] | None = None,
) -> AsyncIterator[Candle]:
    """One subscription. On loss the caller must resync history and open a new stream."""
    check_symbol(symbol)
    check_interval(interval)
    config = ConfigurationWebSocketStreams(
        proxy=_ws_proxy_from_env() if use_wss_proxy else None, reconnect_attempts=1,
    )
    streams = Spot(config_ws_streams=config).websocket_streams
    if streams.url_paths is None:  # SDK 14/15 select the empty path on subscription.
        streams.url_paths = [""]
    loop = asyncio.get_running_loop()
    stopped: asyncio.Future[Exception] = loop.create_future()
    inbox: asyncio.Queue[Candle] = asyncio.Queue(maxsize=8)
    last_wire = loop.time()
    rejected = False

    async def handshake(_session, _context, end):
        # SDK 14/15 log failed handshakes and return None for both a temporary
        # network loss and a refused subscription. Keep only the HTTP decision.
        nonlocal rejected
        rejected = 400 <= end.response.status < 500

    def failure(*_args) -> None:
        if not stopped.done():
            stopped.set_result(ConnectionError("Binance K 线连接中断，须重新同步"))

    def ping(*_args) -> None:
        nonlocal last_wire
        last_wire = loop.time()

    def message(event: KlineResponse) -> None:
        nonlocal last_wire
        if stopped.done():
            return
        try:
            inbox.put_nowait(_decode(event, symbol, interval))
        except asyncio.QueueFull:
            failure()
        except ValueError as exc:
            stopped.set_result(exc)
        else:
            last_wire = loop.time()

    async def subscribe(connection) -> None:
        handle = await connection.kline(symbol=symbol.lower(), interval=KlineIntervalEnum(interval))
        handle.on("message", message)
        try:
            listing = await connection.list_subscribe()
        except ValueError:
            # The SDK includes the exchange error body in this exception.
            raise ConnectionError("Binance 未确认 K 线订阅") from None
        if (
            not isinstance(listing, dict) or "error" in listing or "code" in listing
            or listing.get("result") != [f"{symbol.lower()}@kline_{interval}"]
        ):
            raise ConnectionError("Binance 未确认 K 线订阅")

    try:
        async with asyncio.timeout(_STARTUP_SECONDS):
            trace = TraceConfig()
            trace.on_request_end.append(handshake)
            streams.session = ClientSession(trace_configs=[trace])
            connection = await streams.create_connection()
            if rejected:
                raise BinanceClientError("Binance 拒绝建立 K 线连接")
            if connection is None or len(connection.connections) != 1:
                raise ConnectionError("无法连接 Binance K 线")
            socket = connection.connections[0]
            opened = asyncio.Event()
            for event in ("close", "reconnect", "error"):
                connection.on_connection(event, failure, socket)
            connection.on_connection("ping", ping, socket)
            # The SDK reports opening immediately for an already connected socket.
            connection.on_connection("open", opened.set, socket)
            if not opened.is_set():
                raise ConnectionError("无法确认 Binance K 线连接状态")
            await _guard(subscribe(connection), stopped)

        while True:
            deadline = last_wire + _TRANSPORT_SECONDS
            if loop.time() >= deadline:
                raise TimeoutError("Binance 连接心跳超时，须重新同步")
            try:
                async with asyncio.timeout_at(deadline):
                    candle = await _guard(inbox.get(), stopped)
            except TimeoutError:
                continue  # PING may have extended the transport deadline.
            yield candle
    finally:
        # A failed anext() would otherwise keep the old window usable while
        # the SDK is waiting for the peer to acknowledge the close handshake.
        try:
            if on_stop is not None:
                on_stop()
        finally:
            await _close_streams(streams)
