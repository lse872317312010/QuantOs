import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from bstocks_alpha.streaming import LiveBasisState, _select_instruments
from bstocks_alpha.universe import BStockInstrument


def instrument(symbol: str = "SPYBUSDT") -> BStockInstrument:
    return BStockInstrument(symbol, symbol.removesuffix("USDT"), "USDT", "TRADING", 2)


def test_live_state_pairs_book_and_reference_events() -> None:
    state = LiveBasisState()
    state.on_book(
        SimpleNamespace(s="SPYBUSDT", b="99.0", a="100.0", u=42),
        received_timestamp_ms=1_000,
    )
    state.on_reference(
        SimpleNamespace(s="SPYBUSDT", r="101.0", t=900),
        received_timestamp_ms=1_100,
    )

    observations = state.observations(
        [instrument()],
        observed=datetime.fromtimestamp(1.2, tz=UTC),
    )

    assert len(observations) == 1
    item = observations[0]
    assert item.book_update_id == 42
    assert item.book_age_ms == 200
    assert item.reference_receive_age_ms == 100
    assert item.reference_lag_ms == 300
    assert item.long_convergence_bps == pytest.approx(100.0)
    assert item.available_timestamp_ms == 1200
    assert state.observations([instrument()], observed=datetime.fromtimestamp(1.05, tz=UTC)) == []


def test_live_state_requires_both_event_types() -> None:
    state = LiveBasisState()
    state.on_book(
        SimpleNamespace(s="SPYBUSDT", b="99.0", a="100.0", u=42),
        received_timestamp_ms=1_000,
    )
    assert state.observations([instrument()]) == []


def test_select_instruments_rejects_unknown_symbol() -> None:
    instruments = [instrument()]
    with pytest.raises(ValueError, match="not discovered bStocks"):
        _select_instruments(instruments, {"NOTREALBUSDT"})


def test_flat_quotes_and_silent_streams_replay_with_distinct_freshness(tmp_path):
    from bstocks_alpha.data_plane import BOOK_SOURCE_ID, REFERENCE_SOURCE_ID, register_basis_csv
    from bstocks_alpha.dataset import append_snapshot_csv
    from quantos.data import (
        AnalyticalCatalog,
        DataQualityState,
        SnapshotBuilder,
        SnapshotSourceQuery,
    )

    state = LiveBasisState()
    source = tmp_path / "synthetic.csv"
    product = instrument()
    # Both prices stay flat. Silence starts after the second book and third reference.
    for second in (1, 6, 11, 16):
        millis = second * 1000
        if second <= 6:
            state.on_book(SimpleNamespace(s=product.symbol, b=99, a=100, u=second), millis)
        if second <= 11:
            state.on_reference(SimpleNamespace(s=product.symbol, r=100, t=millis), millis)
        batch = state.observations([product], observed=datetime.fromtimestamp(second, UTC))
        assert append_snapshot_csv(batch, source) == 1

    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    register_basis_csv(catalog, source, output_dir=tmp_path / "parquet")
    builder = SnapshotBuilder(catalog)
    sources = (
        SnapshotSourceQuery(BOOK_SOURCE_ID, "ts_event", "instrument_id", ("bid", "book_update_id")),
        SnapshotSourceQuery(REFERENCE_SOURCE_ID, "ts_event", "instrument_id", ("reference_price",)),
    )
    healthy, stale = DataQualityState.HEALTHY, DataQualityState.STALE
    for second, states in ((6, (healthy, healthy)), (11, (stale, healthy)), (16, (stale, stale))):
        snapshot = builder.build("SPYBUSDT.BINANCE", as_of=datetime.fromtimestamp(second, UTC),
                                 sources=sources)
        assert snapshot.values == {"bid": 99, "book_update_id": 6, "reference_price": 100}
        assert tuple(item.state for item in snapshot.quality) == states


@pytest.mark.parametrize("peer_closes", [False, True])
def test_transport_evidence_from_local_websocket(tmp_path, monkeypatch, capsys, peer_closes):
    import asyncio

    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from bstocks_alpha import streaming

    async def serve(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        subscriptions = []
        async for message in ws:
            if message.type == web.WSMsgType.TEXT:
                data = message.json()
                if data["method"] == "LIST_SUBSCRIPTIONS":
                    await ws.send_json({"id": data["id"], "result": subscriptions})
                    continue
                subscriptions.extend(data["params"])
                await ws.send_json({"id": data["id"], "result": None})
                if len(subscriptions) == 2:
                    tick = {"stream": "spybusdt@bookTicker",
                            "data": {"u": 42, "s": "SPYBUSDT", "b": "99", "B": "1",
                                     "a": "100", "A": "1"}}
                    await ws.send_json(tick)
                    await ws.send_json(tick)
                    await ws.ping(b"private-test-payload")
                    if peer_closes:
                        await ws.close()
        return ws

    async def run():
        app = web.Application()
        app.router.add_get("/stream", serve)
        async with TestServer(app) as server:
            monkeypatch.setenv("STREAM_URL", str(server.make_url("/stream")).replace("http:", "ws:"))
            monkeypatch.setattr(streaming, "discover_bstocks", lambda **kwargs: [instrument()])
            call = streaming.collect_stream(csv_path=str(tmp_path / "samples.csv"),
                                            subscription_delay_seconds=0.25,
                                            duration_seconds=0.1, sample_seconds=0.05)
            async with asyncio.timeout(5):
                if peer_closes:
                    with pytest.raises(ConnectionError, match="closed during collection"):
                        await call
                else:
                    await call

    asyncio.run(run())
    lines = capsys.readouterr().out.splitlines()
    events = [dict(part.split("=", 1) for part in line.split())
              for line in lines if line.startswith("ws_event=")]
    labels = [row["ws_event"] for row in events]
    assert lines[0].startswith("discovery_started observed_at_utc=")
    assert labels[0] == "connect_requested"
    assert labels.count("open") == labels.count("close") == 1
    assert labels.index("open") < labels.index("ping") < labels.index("close")
    assert (labels.index("close") < labels.index("cleanup_requested")) == peer_closes
    socket_ids = {row["connection_id"] for row in events if row["connection_id"] != "-"}
    assert len(socket_ids) == 1
    assert all(datetime.fromisoformat(row["observed_at_utc"]).utcoffset().total_seconds() == 0
               for row in events)
    assert not any("private-test-payload" in line for line in lines)
    quality, = [line for line in lines if line.startswith("ws_quality=")]
    row = json.loads(quality.removeprefix("ws_quality="))
    assert row["book"] == {"accepted": 1, "duplicate": 1}
    assert row["reference"] == {}
    cleanup = next(i for i, line in enumerate(lines) if line.startswith("ws_event=cleanup_requested "))
    assert (lines.index(quality) > cleanup) == peer_closes


@pytest.mark.parametrize("failed_phase", ["discovery", "handshake"])
def test_startup_failure_identifies_stage_without_publishing_quotes(tmp_path, monkeypatch,
                                                                    capsys, failed_phase):
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from bstocks_alpha import streaming

    failure = ConnectionError("private upstream detail")
    rest = Mock()
    discover = Mock(return_value=[instrument()])
    streams = SimpleNamespace(create_connection=AsyncMock(), close_connection=AsyncMock())
    if failed_phase == "discovery":
        discover.side_effect = failure
    else:
        streams.create_connection.side_effect = failure
    monkeypatch.setattr(streaming, "public_spot_client", rest)
    monkeypatch.setattr(streaming, "discover_bstocks", discover)
    monkeypatch.setattr(streaming, "Spot", lambda **_: SimpleNamespace(websocket_streams=streams))
    output = tmp_path / "quotes.csv"
    with pytest.raises(ConnectionError) as exc:
        asyncio.run(streaming.collect_stream(csv_path=str(output), symbols={"spybusdt"},
                                             discovery_timeout_ms=12000))
    assert exc.value is failure
    rest.assert_called_once_with(timeout_ms=12000)
    discover.assert_called_once_with(client=rest.return_value, quote_asset="USDT",
                                     symbols={"SPYBUSDT"})
    lines = capsys.readouterr().out
    assert ("discovery_failed " in lines) == (failed_phase == "discovery")
    assert ("ws_event=connect_requested " in lines) == (failed_phase == "handshake")
    assert ("ws_event=connect_failed " in lines) == (failed_phase == "handshake")
    assert ("ws_event=cleanup_requested " in lines) == (failed_phase == "handshake")
    assert "private upstream detail" not in lines
    assert not output.exists()


@pytest.mark.parametrize("discovered", [[], [instrument()]], ids=["empty", "partial"])
def test_requested_symbol_selection_fails_before_websocket_setup(
    discovered, tmp_path, monkeypatch, capsys,
):
    import asyncio
    from unittest.mock import Mock

    from bstocks_alpha import streaming

    client = Mock()
    monkeypatch.setattr(streaming, "public_spot_client", Mock())
    monkeypatch.setattr(streaming, "discover_bstocks", Mock(return_value=discovered))
    monkeypatch.setattr(streaming, "Spot", client)
    output = tmp_path / "quotes.csv"
    requested = {"SPYBUSDT", "MISSINGBUSDT"}
    with pytest.raises(ValueError, match="MISSINGBUSDT") as exc:
        asyncio.run(streaming.collect_stream(csv_path=str(output), symbols=requested))
    client.assert_not_called()
    assert not output.exists()
    captured = capsys.readouterr()
    assert not captured.err
    assert not any(symbol in captured.out for symbol in requested)
    assert str(exc.value) not in captured.out
    start, failure = captured.out.splitlines()
    assert start.startswith("discovery_started observed_at_utc=")
    assert failure.startswith("discovery_failed observed_at_utc=")
    assert failure.endswith(" error_type=ValueError")


@pytest.mark.parametrize(("origin", "expected"), [
    ("http://127.0.0.1:7890", {"protocol": "http", "host": "127.0.0.1", "port": 7890}),
    ("https://[::1]", {"protocol": "https", "host": "[::1]", "port": 443}),
    ("http://user:secret@localhost", None),
    ("", None),
])
def test_explicit_sdk_proxy_configuration(monkeypatch, origin, expected):
    from bstocks_alpha.streaming import _ws_proxy_from_env

    monkeypatch.setenv("WSS_PROXY", origin)
    if expected is None:
        with pytest.raises(ValueError, match="without credentials"):
            _ws_proxy_from_env()
    else:
        assert _ws_proxy_from_env() == expected


def test_replayed_messages_cannot_replace_or_refresh_live_quotes(tmp_path, capsys):
    from bstocks_alpha.data_plane import BOOK_SOURCE_ID, REFERENCE_SOURCE_ID, register_basis_csv
    from bstocks_alpha.dataset import append_snapshot_csv
    from quantos.data import AnalyticalCatalog, SnapshotBuilder, SnapshotSourceQuery

    source = tmp_path / "ordered.csv"
    state = LiveBasisState()
    product = instrument()

    def book(seq, bid, received):
        state.on_book(SimpleNamespace(s=product.symbol, b=bid, a=bid + 1, u=seq), received)

    def ref(stamp, price, received):
        state.on_reference(SimpleNamespace(s=product.symbol, r=price, t=stamp), received)

    def sample(millis):
        row, = state.observations([product], observed=datetime.fromtimestamp(millis / 1000, UTC))
        assert append_snapshot_csv([row], source) == 1
        return (row.bid, row.book_update_id, row.reference_price, row.reference_timestamp_ms,
                row.book_age_ms, row.reference_receive_age_ms)

    book(42, 99, 1000)
    ref(950, 101, 1000)
    assert sample(1000) == (99, 42, 101, 950, 0, 0)
    # Older and conflicting repeated keys arrive long after the original quote.
    book(41, 90, 6000)
    ref(900, 92, 6000)
    book(42, 91, 6900)
    ref(950, 93, 6900)
    book(42, 99, 6950)
    ref(950, 101, 6950)
    book(47, 95, 999)
    ref(970, 94, 999)
    assert sample(7000) == (99, 42, 101, 950, 6000, 6000)
    # A newer key with unchanged prices is genuinely new evidence. IDs may skip.
    book(48, 99, 8000)
    assert sample(8000) == (99, 48, 101, 950, 0, 7000)
    ref(8100, 101, 8200)
    assert sample(8200) == (99, 48, 101, 8100, 200, 0)
    state.report_quality()
    state.report_quality()
    line, = capsys.readouterr().out.splitlines()
    quality = json.loads(line.removeprefix("ws_quality="))
    assert datetime.fromisoformat(quality.pop("observed_at_utc")).tzinfo == UTC
    expected = {"accepted": 2, "duplicate": 1, "conflict": 1,
                "out_of_order": 1, "clock_rollback": 1}
    assert quality == {"book": expected, "reference": expected}

    catalog = AnalyticalCatalog(tmp_path / "catalog.duckdb")
    register_basis_csv(catalog, source, output_dir=tmp_path / "parquet")
    builder = SnapshotBuilder(catalog)
    queries = (
        SnapshotSourceQuery(BOOK_SOURCE_ID, "ts_event", "instrument_id", ("bid", "book_update_id")),
        SnapshotSourceQuery(REFERENCE_SOURCE_ID, "ts_event", "instrument_id", ("reference_price",)),
    )
    for millis, seq, expected in (
        (1000, 42, ("HEALTHY", "HEALTHY")),
        (7000, 42, ("STALE", "STALE")),
        (8000, 48, ("HEALTHY", "STALE")),
        (8200, 48, ("HEALTHY", "HEALTHY")),
    ):
        snapshot = builder.build("SPYBUSDT.BINANCE", as_of=datetime.fromtimestamp(millis / 1000, UTC),
                                 sources=queries)
        assert snapshot.values == {"bid": 99, "book_update_id": seq, "reference_price": 101}
        assert tuple(q.state.value for q in snapshot.quality) == expected


def test_book_without_id_cannot_erase_known_order_and_symbols_are_independent():
    state = LiveBasisState()
    for symbol, seq in (("SPYBUSDT", None), ("SPYBUSDT", 42), ("SPYBUSDT", None),
                        ("ABCBUSDT", None)):
        state.on_book(SimpleNamespace(s=symbol, b=99, a=100, u=seq), 1000)
        state.on_reference(SimpleNamespace(s=symbol, r=101, t=1000), 1000)
    rows = state.observations([instrument(), instrument("ABCBUSDT")],
                              observed=datetime.fromtimestamp(1, UTC))
    assert [(row.symbol, row.book_update_id) for row in rows] == [("SPYBUSDT", 42), ("ABCBUSDT", None)]


def test_future_reference_cannot_lock_out_a_valid_followup():
    state = LiveBasisState()
    state.on_book(SimpleNamespace(s="SPYBUSDT", b=99, a=100, u=1), 0)
    state.on_reference(SimpleNamespace(s="SPYBUSDT", r=80, t=100_000), 900)
    assert state.observations([instrument()], observed=datetime.fromtimestamp(1, UTC)) == []
    state.on_reference(SimpleNamespace(s="SPYBUSDT", r=101, t=950), 1000)
    row, = state.observations([instrument()], observed=datetime.fromtimestamp(1, UTC))
    assert (row.reference_price, row.book_age_ms) == (101, 1000)


def test_invalid_updates_do_not_poison_order_or_leak_payloads(capsys):
    state = LiveBasisState()
    symbol = "SPYBUSDT"
    state.on_book(SimpleNamespace(s=symbol, b=99, a=100, u=1), 1000)
    state.on_reference(SimpleNamespace(s=symbol, r=101, t=950), 1000)
    state.report_quality()
    capsys.readouterr()

    for bad in ("NaN", "inf", "private-test-payload", 0, -1, True):
        state.on_book(SimpleNamespace(s=symbol, b=bad, a=101, u=999), 2000)
        state.on_reference(SimpleNamespace(s=symbol, r=bad, t=1900), 2000)
    for key in ("abc", 2.1, True, -1):
        state.on_book(SimpleNamespace(s=symbol, b=99, a=100, u=key), 2000)
        state.on_reference(SimpleNamespace(s=symbol, r=101, t=key), 2000)
    state.on_book(SimpleNamespace(s=symbol, b=110, a=90, u=999), 2000)
    state.on_book(SimpleNamespace(s=symbol, b=99, a=100), 2000)
    state.on_book(SimpleNamespace(s=symbol, b=99), 2000)
    state.on_reference(SimpleNamespace(s=symbol, r=101), 2000)
    state.on_reference(SimpleNamespace(s=symbol, r=101, t=2001), 2000)
    row, = state.observations([instrument()], observed=datetime.fromtimestamp(2, UTC))
    assert (row.book_age_ms, row.reference_receive_age_ms) == (1000, 1000)

    state.on_book(SimpleNamespace(s=symbol, b="100", a="101", u="2"), 2100)
    state.on_reference(SimpleNamespace(s=symbol, r="102", t="1100"), 2100)
    row, = state.observations([instrument()], observed=datetime.fromtimestamp(2.1, UTC))
    assert (row.book_update_id, row.reference_price) == (2, 102)
    state.report_quality()
    line, = capsys.readouterr().out.splitlines()
    assert "private-test-payload" not in line and symbol not in line
    report = json.loads(line.removeprefix("ws_quality="))
    assert report["book"] == {"accepted": 1, "invalid_value": 11, "missing_update_id": 1,
                              "missing_field": 1}
    assert report["reference"] == {"accepted": 1, "invalid_value": 10, "future_timestamp": 1,
                                   "missing_field": 1}
