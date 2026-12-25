"""A cancelled handler does not stop its worker or authorize a stale replay."""

import asyncio
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from quantos.chart import server
from quantos.chart.candles import Candle
from quantos.chart.window import Window


@pytest.mark.parametrize("cancel", [True, False], ids=["disconnect", "new-final"])
def test_replay_does_not_overlap_or_publish_a_retired_window(monkeypatch, cancel):
    def request(revision):
        body = {
            "id": revision,
            "fast": 1,
            "slow": 2,
            "cash": 1000,
            "units": 1,
            "fee_bps": 5,
            "slip_bps": 2,
        }
        return SimpleNamespace(content_type="application/json", json=AsyncMock(return_value=body))

    async def exercise():
        loop = asyncio.get_running_loop()
        started, release = asyncio.Event(), Event()
        simulate = server.chart_replay
        runs = []

        def blocked(rows, settings):
            runs.append(len(rows))
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            return simulate(rows, settings)

        monkeypatch.setattr(server, "chart_replay", blocked)
        desk = server._Desk(False)
        bars = [
            Candle(
                symbol="BTCUSDT",
                interval="1m",
                open_ms=t,
                close_ms=t + 59_999,
                open=100,
                high=103,
                low=99,
                close=101,
                volume=100,
                closed=True,
                as_of_ms=t + 60_000,
                received_ms=t + 60_001,
            )
            for t in range(0, 240_000, 60_000)
        ]
        view = Window("BTCUSDT", "1m", bars[:3])
        desk.windows[view.revision] = view
        task = asyncio.create_task(desk.replay(request(view.revision)))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                del desk.windows[view.revision]
                view.apply(bars[3])
                desk.windows[view.revision] = view
            busy = await asyncio.wait_for(desk.replay(request(view.revision)), timeout=2)
            assert busy.status == 429 and runs == [3]
        finally:
            release.set()

        if not cancel:
            assert (await task).status == 409
        await asyncio.wait_for(desk.replaying.acquire(), timeout=3)
        desk.replaying.release()
        assert (await desk.replay(request(view.revision))).status == 200
        assert runs == [3, 3 if cancel else 4]

    asyncio.run(exercise())
