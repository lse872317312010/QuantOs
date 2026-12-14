import pytest

from bstocks_alpha import universe


def test_candidate_symbols_filters_to_trading_usdt_b_suffix() -> None:
    payload = {
        "symbols": [
            {"symbol": "SPYBUSDT", "baseAsset": "SPYB", "quoteAsset": "USDT", "status": "TRADING"},
            {"symbol": "BTCUSDT", "baseAsset": "BTC", "quoteAsset": "USDT", "status": "TRADING"},
            {"symbol": "SPYBUSDC", "baseAsset": "SPYB", "quoteAsset": "USDC", "status": "TRADING"},
            {"symbol": "OLDBUSDT", "baseAsset": "OLDB", "quoteAsset": "USDT", "status": "BREAK"},
        ]
    }
    result = universe._candidate_symbols(payload)
    assert [item["symbol"] for item in result] == ["SPYBUSDT"]


@pytest.mark.parametrize(("symbols", "queried"), [
    (None, ["SPYBUSDT", "BNBUSDT"]),
    ({"SPYBUSDT"}, ["SPYBUSDT"]),
    ({"SPYBUSDT", "UNRELATED"}, ["SPYBUSDT"]),
    ({"UNKNOWN"}, []),
])
def test_discover_bstocks_confirms_external_reference(monkeypatch, symbols, queried) -> None:
    def metadata(**kwargs):
        if symbols and len(symbols) == 1:
            assert kwargs["symbol"] in symbols
            assert "symbol_status" not in kwargs
        else:
            assert kwargs["symbol_status"] == "TRADING"
        return {
            "symbols": [
                {
                    "symbol": "SPYBUSDT",
                    "baseAsset": "SPYB",
                    "quoteAsset": "USDT",
                    "status": "TRADING",
                },
                {
                    "symbol": "BNBUSDT",
                    "baseAsset": "BNB",
                    "quoteAsset": "USDT",
                    "status": "TRADING",
                },
            ]
        }

    monkeypatch.setattr(universe, "exchange_info", metadata)
    calls = []

    def fake_reference_calculation(symbol, client=None):
        calls.append(symbol)
        if symbol == "SPYBUSDT":
            return {
                "symbol": symbol,
                "calculationType": "EXTERNAL",
                "externalCalculationId": 2,
            }
        return {
            "symbol": symbol,
            "calculationType": "ARITHMETIC_MEAN",
            "bucketCount": 80,
            "bucketWidthMs": 3750,
        }

    monkeypatch.setattr(universe, "reference_price_calculation", fake_reference_calculation)

    result = universe.discover_bstocks(symbols=symbols)
    assert calls == queried
    if not queried:
        assert result == []
        return
    assert [item.symbol for item in result] == ["SPYBUSDT"]
    assert result[0].inferred_underlying_ticker == "SPY"
