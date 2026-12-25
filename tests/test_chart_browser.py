"""Optional offline chart smoke test with a locally installed Chromium and Playwright."""

import asyncio
import shutil
from dataclasses import replace
from time import time_ns

import pytest
from aiohttp.test_utils import TestServer
from binance_common.errors import BadRequestError, UnauthorizedError

from quantos.chart import server
from quantos.chart.candles import Candle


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
            current = replace(rows[-1], close=11.000125, volume=5.5, as_of_ms=boundary - 200)
            await ticks.put(current)
            await browser.expect(page.locator("#price")).to_have_text("11.000125")
            await browser.expect(page.locator("#volume")).to_have_text("5.5")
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
            await ticks.put(replace(current, volume=7, closed=True, as_of_ms=boundary))
            await browser.expect(page.locator("#volume")).to_have_text("7")
            await page.locator("#result").wait_for(state="hidden")
            assert await page.evaluate("markers.markers().length") == 0
            assert not errors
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
