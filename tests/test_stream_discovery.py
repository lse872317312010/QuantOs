"""Discovery must never expand an explicit selection or start an empty session."""

import asyncio
from unittest.mock import Mock

import pytest
from binance_sdk_spot.rest_api.models.reference_price_calculation_response import (
    ReferencePriceCalculationResponse,
)

from bstocks_alpha import streaming, universe
from bstocks_alpha.binance_market import _to_builtin

SYMBOL = "SPYBUSDT"
ITEM = {"symbol": SYMBOL, "baseAsset": "SPYB", "quoteAsset": "USDT", "status": "TRADING"}


@pytest.mark.parametrize("argument", ["", "  ", " , , "])
def test_empty_cli_selection_never_requests_all_symbols(monkeypatch, capsys, argument):
    client = Mock(side_effect=AssertionError("unexpected client"))
    monkeypatch.setattr(streaming, "public_spot_client", client)
    monkeypatch.setattr("sys.argv", ["bstocks-stream", "--symbols", argument])
    with pytest.raises(SystemExit) as exc:
        streaming.main()
    assert exc.value.code == 2
    assert "--symbols" in capsys.readouterr().err
    client.assert_not_called()


@pytest.mark.parametrize("options", [
    {"symbols": set()},
    {"symbols": {" "}},
    {"symbols": {f"S{i}BUSDT" for i in range(513)}},
    {"duration_seconds": float("inf")},
    {"duration_seconds": float("nan")},
    {"sample_seconds": float("inf")},
    {"sample_seconds": float("nan")},
    {"subscription_delay_seconds": float("nan")},
    {"subscription_delay_seconds": float("inf")},
    {"discovery_timeout_ms": float("nan")},
])
def test_invalid_collection_settings_never_initiate_discovery(monkeypatch, tmp_path, options):
    client = Mock(side_effect=AssertionError("unexpected client"))
    monkeypatch.setattr(streaming, "public_spot_client", client)
    with pytest.raises(ValueError):
        asyncio.run(streaming.collect_stream(csv_path=str(tmp_path / "unused.csv"), **options))
    client.assert_not_called()


def test_empty_direct_selection_rejected_before_exchange_info(monkeypatch):
    metadata = Mock(side_effect=AssertionError("unexpected exchange_info"))
    monkeypatch.setattr(universe, "exchange_info", metadata)
    with pytest.raises(ValueError, match="symbols"):
        universe.discover_bstocks(symbols=set())
    metadata.assert_not_called()


@pytest.mark.parametrize("reported", [None, "OTHERBUSDT", SYMBOL])
def test_external_reference_must_identify_the_requested_symbol(monkeypatch, reported):
    metadata = Mock(return_value={"symbols": [ITEM]})
    monkeypatch.setattr(universe, "exchange_info", metadata)
    response = ReferencePriceCalculationResponse(
        symbol=reported, calculationType="EXTERNAL", externalCalculationId=2,
    )
    calculation = Mock(return_value=_to_builtin(response))
    monkeypatch.setattr(universe, "reference_price_calculation", calculation)

    items = universe.discover_bstocks(symbols={" spybusdt "})
    metadata.assert_called_once_with(symbol=SYMBOL, client=None)
    calculation.assert_called_once_with(SYMBOL, client=None)
    assert [item.symbol for item in items] == ([SYMBOL] if reported == SYMBOL else [])


@pytest.mark.parametrize("items", [[], [ITEM, ITEM]], ids=["empty", "duplicate"])
def test_unusable_trading_list_fails_before_creating_socket(monkeypatch, tmp_path, capsys, items):
    monkeypatch.setattr(universe, "exchange_info", Mock(return_value={"symbols": items}))
    monkeypatch.setattr(universe, "reference_price_calculation", Mock(return_value={
        "symbol": SYMBOL, "calculationType": "EXTERNAL", "externalCalculationId": 2,
    }))
    monkeypatch.setattr(streaming, "public_spot_client", Mock())
    socket = Mock(side_effect=AssertionError("unexpected WebSocket"))
    monkeypatch.setattr(streaming, "Spot", socket)
    path = tmp_path / "unused.csv"
    with pytest.raises(ValueError):
        asyncio.run(streaming.collect_stream(csv_path=str(path)))
    events = capsys.readouterr().out
    assert "discovery_failed " in events and "connect_requested" not in events
    assert SYMBOL not in events
    socket.assert_not_called()
    assert not path.exists()
