"""Optional offline chart smoke test with a locally installed Chromium and Playwright."""

import asyncio
import json
import shutil
from dataclasses import replace
from time import time_ns

import pytest
from aiohttp.test_utils import TestServer
from binance_common.errors import BadRequestError, UnauthorizedError

from quantos.chart import server
from quantos.chart.candles import Candle
from quantos.chart.window import HISTORY, Window


async def download(page, button, suffix):
    async with page.expect_download() as event:
        await page.locator(button).click()
    file = await event.value
    assert file.suggested_filename.endswith(suffix)
    return (await file.path()).read_bytes()


async def snapshot(page):
    return json.loads(await download(page, "#snapshot", ".snapshot.json"))


def test_chart_revises_ohlcv_and_retires_simulation(monkeypatch):
    browser = pytest.importorskip("playwright.async_api")
    chromium = shutil.which("chromium")
    if not chromium:
        pytest.skip("Requires a locally installed Chromium")
    boundary = time_ns() // 60_000_000_000 * 60_000

    def candle(i):
        start = boundary - (40 - i) * 60_000
        x = 10 + abs(i % 16 - 8)
        return Candle(
            symbol="BTCUSDT",
            interval="1m",
            open_ms=start,
            close_ms=start + 59_999,
            open=x,
            high=x + 1,
            low=x - 1,
            close=x,
            volume=3,
            closed=i < 39,
            as_of_ms=boundary - 500,
            received_ms=boundary,
        )

    rows = [candle(i) for i in range(40)]
    rows[0] = replace(rows[0], volume=0)
    ticks = asyncio.Queue()

    async def updates(*args, **kwargs):
        while True:
            yield await ticks.get()

    monkeypatch.setattr(server, "history", lambda *args: rows)
    monkeypatch.setattr(server, "updates", updates)

    async def exercise():
        async with TestServer(server.create_app()) as app, browser.async_playwright() as pw:
            chromium_app = await pw.chromium.launch(executable_path=chromium)
            page = await chromium_app.new_page()
            page.set_default_timeout(5000)
            errors = []
            page.on("pageerror", lambda error: errors.append(error))
            await page.goto(str(app.make_url("/")))
            await page.locator("#chart canvas").first.wait_for()
            await browser.expect(page.locator("#volume")).to_have_text("3")
            await browser.expect(page.locator("#pushCount")).to_have_text("0")
            await browser.expect(page.locator("#latency")).to_have_text("—")
            initial = await snapshot(page)
            assert initial == {
                "schema": "quantos.chart-snapshot.v1", "source": "binance.spot.klines",
                "symbol": "BTCUSDT", "interval": "1m",
                "bars": Window("BTCUSDT", "1m", rows[:-1]).snapshot()["bars"],
            }
            current = replace(rows[-1], close=11.000125, volume=5.5, as_of_ms=boundary - 200)
            await ticks.put(current)
            await browser.expect(page.locator("#price")).to_have_text("11.000125")
            await browser.expect(page.locator("#volume")).to_have_text("5.5")
            await browser.expect(page.locator("#pushCount")).to_have_text("1")
            await browser.expect(page.locator("#closeCount")).to_have_text("0")
            await browser.expect(page.locator("#latency")).to_have_text("200 ms")
            assert await snapshot(page) == initial
            # Ignore duplicate and late events. A new event with unchanged prices still counts.
            await ticks.put(current)
            await ticks.put(rows[-1])
            await ticks.put(replace(current, as_of_ms=boundary - 100))
            await browser.expect(page.locator("#latency")).to_have_text("100 ms")
            await browser.expect(page.locator("#pushCount")).to_have_text("2")
            assert await page.evaluate(
                "candles.data().length === 40 && volume.data().length === 40"
            )
            assert await page.evaluate("volume.data().at(-1).value") == 5.5
            assert await page.evaluate("volume.priceFormatter().format(0.00004)") == "0.00004"
            async with page.expect_response("**/api/replay") as response:
                await page.locator("#run").click()
            report = await (await response.value).json()
            assert report["engine"] == "backtrader" and report["chart"]["closed_count"] == 39
            await page.locator("#result").wait_for()
            fills = len(report["strategy"]["orders"])
            assert fills > 0 and await page.evaluate("markers.markers().length") == fills
            assert json.loads(await download(page, "#json", ".json")) == report
            assert await download(page, "#csv", ".csv") == report["chart"]["ohlc_csv"].encode()
            await ticks.put(replace(current, volume=7, closed=True, as_of_ms=boundary))
            await browser.expect(page.locator("#volume")).to_have_text("7")
            await page.locator("#result").wait_for(state="hidden")
            assert await page.evaluate("markers.markers().length") == 0
            await browser.expect(page.locator("#pushCount")).to_have_text("3")
            await browser.expect(page.locator("#closeCount")).to_have_text("1")
            await browser.expect(page.locator("#latency")).to_have_text("0 ms")
            sealed = (await snapshot(page))["bars"]
            assert sealed[:-1] == initial["bars"]
            assert sealed[-1]["close"] == 11.000125 and sealed[-1]["volume"] == 7
            assert sealed[-1]["closed"] and sealed[-1]["as_of_ms"] == boundary
            assert not errors
            await chromium_app.close()

    asyncio.run(exercise())


def test_snapshot_follows_live_window_and_expires_on_disconnect_or_switch(monkeypatch):
    browser = pytest.importorskip("playwright.async_api")
    chromium = shutil.which("chromium")
    if not chromium:
        pytest.skip("Requires a locally installed Chromium")
    boundary = time_ns() // 60_000_000_000 * 60_000
    live = Candle(
        symbol="BTCUSDT", interval="1m", open_ms=boundary - 60_000, close_ms=boundary - 1,
        open=11, high=12, low=10, close=11, volume=3.25, closed=False,
        as_of_ms=boundary - 500, received_ms=boundary,
    )
    history = [
        replace(live, open_ms=live.open_ms - i * 60_000, close_ms=live.close_ms - i * 60_000,
                closed=True)
        for i in range(HISTORY, 0, -1)
    ]
    ticks = asyncio.Queue()

    async def updates(*args, **kwargs):
        while True:
            yield await ticks.get()

    def load(symbol, interval, limit):
        return history if symbol == "BTCUSDT" else [replace(live, symbol=symbol)]

    monkeypatch.setattr(server, "history", load)
    monkeypatch.setattr(server, "updates", updates)

    async def exercise():
        async with TestServer(server.create_app()) as app, browser.async_playwright() as pw:
            chromium_app = await pw.chromium.launch(executable_path=chromium)
            page = await chromium_app.new_page()
            await page.clock.install()
            await page.goto(str(app.make_url("/")))
            button = browser.expect(page.locator("#snapshot"))
            count = browser.expect(page.locator("#pushCount"))
            await button.to_be_enabled()
            await ticks.put(live)
            await count.to_have_text("1")
            await ticks.put(replace(live, closed=True, as_of_ms=boundary))
            await count.to_have_text("2")
            await page.clock.fast_forward(9000)
            await browser.expect(page.locator("#status")).to_have_text("等待新行情")
            bars = (await snapshot(page))["bars"]
            assert len(bars) == HISTORY and bars[0]["time"] == history[1].open_ms // 1000
            assert bars[-1]["time"] == live.open_ms // 1000 and bars[-1]["closed"]
            for width in (320, 390, 1366):
                await page.set_viewport_size({"width": width, "height": 880})
                assert await page.evaluate("""() =>
                    document.documentElement.scrollWidth <= innerWidth &&
                    ['feedDetail', 'receipts', 'snapshot'].every(id =>
                        $(id).scrollWidth <= $(id).clientWidth)
                """)
            await page.evaluate('window.dispatchEvent(new Event("offline"))')
            await button.to_be_disabled()
            await count.to_have_text("0")
            await browser.expect(page.locator("#closeCount")).to_have_text("0")
            await browser.expect(page.locator("#latency")).to_have_text("—")
            await page.evaluate('window.dispatchEvent(new Event("online"))')
            await button.to_be_enabled()
            await count.to_have_text("0")
            await page.locator("#choose").click()
            await page.locator('[data-symbol="ETHUSDT"]').click()
            await browser.expect(page.locator("#scope")).to_contain_text("ETHUSDT")
            await button.to_be_disabled()  # Only a forming bar, never use the BTC prefix.
            await chromium_app.close()

    asyncio.run(exercise())


def test_refusal_survives_page_and_network_events_until_manual_retry(monkeypatch):
    browser = pytest.importorskip("playwright.async_api")
    chromium = shutil.which("chromium")
    if not chromium:
        pytest.skip("Requires a locally installed Chromium")
    calls = []

    def reject(*args):
        calls.append(args)
        raise UnauthorizedError() if len(calls) == 1 else BadRequestError()

    monkeypatch.setattr(server, "history", reject)

    async def exercise():
        async with TestServer(server.create_app()) as app, browser.async_playwright() as pw:
            chromium_app = await pw.chromium.launch(executable_path=chromium)
            page = await chromium_app.new_page()
            await page.goto(str(app.make_url("/")))
            detail = browser.expect(page.locator("#sync"))
            await detail.to_contain_text("停止自动重试")
            await browser.expect(page.locator("#snapshot")).to_be_disabled()
            await page.evaluate("""() => {
                window.dispatchEvent(new Event("offline"));
                window.dispatchEvent(new Event("online"));
                document.dispatchEvent(new Event("visibilitychange"));
            }""")
            await detail.to_contain_text("停止自动重试")
            await page.locator("#refresh").click()
            await detail.to_contain_text("核对现货交易对")
            assert len(calls) == 2
            await chromium_app.close()

    asyncio.run(exercise())
