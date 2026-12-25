"""Opt-in local chart. A browser connection owns one bounded, read-only market view."""

import argparse
import asyncio
import json
import logging
import re
from contextlib import aclosing
from pathlib import Path

from aiohttp import ClientError, ClientResponseError, web
from binance_common import errors as spot_errors

from bstocks_alpha.klines import history, updates
from bstocks_alpha.streaming import _ws_proxy_from_env
from quantos.backtest import Settings

from .candles import PERIODS_MS, check_interval, check_symbol
from .replay import chart_replay, closed_csv
from .window import HISTORY, Window

STATIC = Path(__file__).with_name("static")
MAX_STREAMS = 4
_FIT = {"fast", "slow", "cash", "units", "fee_bps", "slip_bps"}
_LOG = logging.getLogger(__name__)
# The REST SDK uses status_code for an exchange code, not the HTTP status.
# Unknown 4xx responses (including 451) become ClientError without a status.
_REJECTED = (
    spot_errors.UnauthorizedError,
    spot_errors.ForbiddenError,
    spot_errors.NotFoundError,
    spot_errors.RateLimitBanError,
    spot_errors.TooManyRequestsError,
    spot_errors.ClientError,
)


@web.middleware
async def _local(request: web.Request, handler):
    # Keep a browser on another origin from opening feeds or running simulations.
    if (
        not re.fullmatch(r"(localhost|127\.0\.0\.1)(:[0-9]{1,5})?", request.host)
        or request.headers.get("Sec-Fetch-Site", "none") not in ("same-origin", "none")
        or request.headers.get("Origin", f"http://{request.host}") != f"http://{request.host}"
    ):
        raise web.HTTPForbidden()
    return await handler(request)


async def _headers(request, response):
    response.headers.update(
        {
            "Content-Security-Policy": (
                "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
                "form-action 'self'; base-uri 'none'"
            ),
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
        }
    )


async def _send(response, message):
    data = json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    async with asyncio.timeout(5):
        await response.write(f"data: {data}\n\n".encode())


def _error(message, status=400):
    return web.json_response({"message": message}, status=status)


async def _worker(slots, function, *args):
    # Disconnecting cancels the HTTP handler but cannot stop a running SDK/engine
    # thread. Release its slot on actual completion, even if the client has gone.
    await slots.acquire()
    job = asyncio.create_task(asyncio.to_thread(function, *args))

    def finished(task):
        slots.release()
        if not task.cancelled():
            task.exception()

    job.add_done_callback(finished)
    return await asyncio.shield(job)


class _Desk:
    def __init__(self, use_wss_proxy: bool):
        self.proxy = use_wss_proxy
        self.connections = 0
        self.windows: dict[str, Window] = {}
        self.loading = asyncio.Semaphore(MAX_STREAMS)
        self.replaying = asyncio.Lock()

    async def _follow(self, view, source, response):
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout(view.wait_ms / 1000) as deadline:
                async for candle in source:
                    old_id = view.revision
                    event = view.apply(candle)
                    if event is not None:
                        if view.revision != old_id:
                            del self.windows[old_id]
                            self.windows[view.revision] = view
                        if not view.wait_ms:
                            raise TimeoutError("overdue final")
                        deadline.reschedule(loop.time() + view.wait_ms / 1000)
                        await _send(response, event)
            raise ConnectionError("stream ended")
        finally:
            # Retire a disputed window before awaiting the SDK close handshake.
            self.windows.pop(view.revision, None)

    async def stream(self, request):
        try:
            symbol = check_symbol(request.query.get("symbol", ""))
            interval = check_interval(request.query.get("interval", ""))
        except ValueError as exc:
            return _error(str(exc))
        if self.connections >= MAX_STREAMS:
            return _error("打开的图表过多，请先关闭其他页面", 429)

        self.connections += 1
        view = None
        response = web.StreamResponse(
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "X-Accel-Buffering": "no",
            }
        )
        try:
            await response.prepare(request)
            async with asyncio.timeout(16):
                rows = await _worker(self.loading, history, symbol, interval, HISTORY)
            view = Window(symbol, interval, rows)
            if not view.wait_ms:
                raise TimeoutError("outdated history")
            self.windows[view.revision] = view
            await _send(response, view.snapshot())

            def retire():
                self.windows.pop(view.revision, None)

            feed = updates(symbol, interval, use_wss_proxy=self.proxy, on_stop=retire)
            async with aclosing(feed) as source:
                await self._follow(view, source, response)
        except (OSError, ClientError, spot_errors.Error, ValueError, RuntimeError) as exc:
            # Never return SDK diagnostics, network settings or upstream bodies.
            _LOG.warning("Chart feed stopped (%s)", type(exc).__name__)
            if request.transport is not None and not request.transport.is_closing():
                message = (
                    "无法获取历史行情，请检查交易对及网络"
                    if view is None
                    else "行情流中断或数据不连续，需重新同步"
                )
                retryable = True
                if isinstance(exc, spot_errors.BadRequestError):
                    message, retryable = "币安未接受查询，请核对现货交易对", False
                elif isinstance(exc, _REJECTED) or (
                    isinstance(exc, ClientResponseError) and 400 <= exc.status < 500
                ):
                    message, retryable = "币安限制了行情访问，已停止自动重试", False
                await _send(response, {"kind": "error", "message": message, "retryable": retryable})
        finally:
            if view is not None:
                self.windows.pop(view.revision, None)
            self.connections -= 1
        return response

    async def replay(self, request):
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) != _FIT | {"id"}:
                raise ValueError
            revision = body.pop("id")
            if type(revision) is not str or any(type(v) not in (int, float) for v in body.values()):
                raise ValueError
        except (ValueError, RecursionError):
            return _error("请提交完整的回测参数")
        view = self.windows.get(revision)
        if view is None:
            return _error("行情窗口已变化，请用当前数据重新运行", 409)
        if self.replaying.locked():
            return _error("已有回测运行中，请稍后重试", 429)
        try:
            settings = Settings(**body)
            rows = tuple(view.rows)
            report = await _worker(self.replaying, chart_replay, rows, settings)
            if self.windows.get(revision) is not view:
                return _error("回测期间行情窗口已变化，请重新运行", 409)
            report["chart"]["ohlc_csv"] = closed_csv(rows).decode()
            return web.json_response(report)
        except (ValueError, RuntimeError) as exc:
            return _error(str(exc), 422)


def create_app(*, symbol="BTCUSDT", interval="1m", use_wss_proxy=False) -> web.Application:
    desk = _Desk(use_wss_proxy)
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    page = page.replace("__SYMBOL__", check_symbol(symbol)).replace(
        "__INTERVAL__", check_interval(interval)
    )

    async def index(request):
        return web.Response(text=page, content_type="text/html")

    app = web.Application(middlewares=[_local], client_max_size=4096)
    app.on_response_prepare.append(_headers)
    app.router.add_get("/", index)
    assets = {
        "/chart.css": "chart.css",
        "/chart.js": "chart.js",
        "/replay.js": "replay.js",
        "/lightweight-charts.js": "vendor/lightweight-charts.js",
        "/NOTICE": "vendor/NOTICE",
        "/LICENSE": "vendor/LICENSE",
        "/fancy-canvas-LICENSE": "vendor/fancy-canvas-LICENSE",
    }

    async def asset(request):
        if request.path in ("/NOTICE", "/LICENSE", "/fancy-canvas-LICENSE"):
            return web.Response(text=(STATIC / assets[request.path]).read_text(encoding="utf-8"))
        return web.FileResponse(STATIC / assets[request.path])

    for path in assets:
        app.router.add_get(path, asset)
    app.router.add_get("/api/stream", desk.stream, allow_head=False)
    app.router.add_post("/api/replay", desk.replay)
    return app


def main():
    parser = argparse.ArgumentParser(description="QuantOs · Binance 现货行情和 Backtrader 历史回测")
    parser.add_argument("--symbol", default="BTCUSDT", type=str.upper)
    parser.add_argument("--interval", default="1m", choices=PERIODS_MS)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--use-wss-proxy", action="store_true", help="使用已有 WSS_PROXY 网关")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口须为 1–65535")
    try:
        if args.use_wss_proxy:
            _ws_proxy_from_env()
        app = create_app(
            symbol=args.symbol, interval=args.interval, use_wss_proxy=args.use_wss_proxy
        )
    except ValueError as exc:
        parser.error(str(exc))
    web.run_app(
        app,
        host="127.0.0.1",
        port=args.port,
        handler_cancellation=True,
        access_log=None,
    )


if __name__ == "__main__":
    main()
