"""Malformed or misattributed inputs must not create directional evidence."""

from datetime import UTC, datetime
from itertools import permutations
from math import isfinite
from types import SimpleNamespace

import pytest

from bstocks_alpha.evidence import BStocksBasisEvidenceProvider
from bstocks_alpha.scanner import rank_anomalies
from bstocks_alpha.snapshot import _observation, collect_basis_snapshot
from bstocks_alpha.universe import BStockInstrument
from quantos.data import MarketSnapshot
from quantos.evidence.engine import EvidenceEngine

NOW = datetime(2026, 11, 1, 6, tzinfo=UTC)
A, B = (BStockInstrument(s, s, "USDT", "TRADING", 2) for s in ("A", "B"))
BOOK = {"symbol": "A", "bidPrice": "99", "askPrice": "101"}
REF = {"symbol": "A", "referencePrice": "100", "timestamp": 123}


def batch(books, reference=REF):
    def price(*, symbol):
        return SimpleNamespace(data=lambda: reference if symbol == "A" else REF | {"symbol": "B"})

    client = SimpleNamespace(
        rest_api=SimpleNamespace(
            ticker_book_ticker=lambda: SimpleNamespace(
                data=lambda: [*books, BOOK | {"symbol": "B"}]
            ),
            reference_price=price,
        )
    )
    return collect_basis_snapshot([A, B], client=client)


def assert_only_b(result):
    assert [row.symbol for row in result.observations] == ["B"]
    assert [failure.symbol for failure in result.failures] == ["A"]
    assert rank_anomalies(list(result.observations)) == []


@pytest.mark.parametrize("identity", ["OTHER", "", None, True])
def test_reference_for_another_symbol_is_a_per_symbol_failure(identity):
    assert_only_b(batch([BOOK], REF | {"symbol": identity, "referencePrice": "200"}))


def test_omitted_optional_symbol_and_unambiguous_book_repeats_are_compatible():
    result = batch([BOOK, BOOK.copy()], {"referencePrice": "100", "timestamp": 123})
    assert result.failures == ()
    assert [(r.symbol, r.mid) for r in result.observations] == [("A", 100), ("B", 100)]


def test_ticker_order_does_not_resolve_a_conflicting_book_or_poison_other_symbols():
    for entries in permutations((BOOK, BOOK | {"bidPrice": "65"})):
        assert_only_b(batch(entries))
    assert_only_b(batch([None, {"symbol": ["A"]}]))


def test_direct_snapshot_cannot_relabel_a_different_book():
    with pytest.raises(ValueError, match="symbol"):
        _observation(
            B,
            BOOK,
            REF | {"symbol": "B"},
            observed_at_utc=NOW.isoformat(),
            observed_timestamp_ms=1000,
        )


def evidence(bid, ask, ref):
    s = MarketSnapshot(
        "A.BINANCE",
        NOW,
        {
            "book_bid": bid,
            "book_ask": ask,
            "reference_price": ref,
        },
        (),
    )
    provider = BStocksBasisEvidenceProvider()
    return EvidenceEngine((provider,), required_providers=(provider.name,)).collect(
        instrument=s.instrument_id,
        as_of=NOW,
        context={"snapshot": s},
    )


@pytest.mark.parametrize(
    ("bid", "ask", "ref"),
    [
        ("NaN", "101", "100"),
        ("99", float("inf"), "100"),
        ("99", "101", "NaN"),
        ("99", "101", "Infinity"),
        ("99", "101", 1e-305),  # finite prices, non-finite edge expressed in bps
        (1e-290, 1e-289, 1e16),
        (1e308, 1e308, 1e308),
        (True, 101, 100),
        (99, 101, True),
        pytest.param(99, 101, 10**400, id="conversion-overflow"),
        (99, 101, 0),
        (102, 101, 100),
    ],
)
def test_invalid_quote_fails_before_snapshot_ranking_and_required_evidence(bid, ask, ref):
    assert_only_b(batch([BOOK | {"bidPrice": bid, "askPrice": ask}], REF | {"referencePrice": ref}))
    result = evidence(bid, ask, ref)
    assert not result.evidence
    assert len(result.failures) == 1 and result.failures[0].required


@pytest.mark.parametrize("ref", [98, 100, 102])
def test_snapshot_and_evidence_preserve_the_same_finite_basis_and_edges(ref):
    quote = batch([BOOK], REF | {"referencePrice": ref}).observations[0]
    result = evidence(99, 101, ref)
    assert not result.failures
    (item,) = result.evidence
    for key in ("basis_bps", "gross_convergence_edge_bps"):
        assert isfinite(item.metadata[key]) and item.metadata[key] == getattr(quote, key)
    assert item.metadata["long_edge_bps"] == (ref / 101 - 1) * 10_000
    assert item.metadata["short_edge_bps"] == (99 / ref - 1) * 10_000
    assert item.metadata["preferred_side"] == ("SHORT" if ref < 100 else "LONG")


def test_equivalent_book_encodings_match_but_bool_cannot_alias_one():
    same = BOOK | {"bidPrice": "99.0", "askPrice": 101}
    for items in permutations((BOOK, same)):
        assert batch(items).failures == ()
    for items in permutations((BOOK | {"bidPrice": 1}, BOOK | {"bidPrice": True})):
        assert_only_b(batch(items))


def test_no_cross_symbol_fallback_in_the_sdk_response():
    from binance_sdk_spot.rest_api.models.reference_price_response import ReferencePriceResponse

    # Official model conversion retains an explicitly different symbol.
    response = ReferencePriceResponse(symbol="B", referencePrice="200", timestamp=123)
    assert_only_b(batch([BOOK], response))


def test_rest_milliseconds_match_utc_text_even_at_a_float_rounding_boundary(monkeypatch):
    from bstocks_alpha import snapshot

    now = datetime(1970, 1, 1, 0, 0, 1, 1000, tzinfo=UTC)
    monkeypatch.setattr(snapshot, "datetime", SimpleNamespace(now=lambda tz: now))
    result = batch([BOOK], REF | {"timestamp": 1001})
    assert result.failures == ()
    a, b = result.observations
    assert a.observed_at_utc == now.isoformat()
    assert a.observed_timestamp_ms == b.available_timestamp_ms == 1001
    assert a.reference_lag_ms == a.book_age_ms == 0


@pytest.mark.parametrize("rollback_us", [1, 1000, 3000])
def test_a_later_reference_cannot_precede_an_earlier_receipt_in_the_batch(monkeypatch, rollback_us):
    from datetime import timedelta

    from bstocks_alpha import snapshot

    seq = iter([NOW - timedelta(seconds=1), NOW, NOW - timedelta(microseconds=rollback_us), NOW])
    monkeypatch.setattr(snapshot, "datetime", SimpleNamespace(now=lambda tz: next(seq)))
    monkeypatch.setattr(snapshot, "book_tickers", lambda client: [
        BOOK | {"symbol": name} for name in ("A", "B", "C")
    ])
    monkeypatch.setattr(snapshot, "reference_price", lambda symbol, client: REF | {"symbol": symbol})
    c = BStockInstrument("C", "C", "USDT", "TRADING", 2)
    result = collect_basis_snapshot([A, B, c])
    assert [r.symbol for r in result.observations] == ["A", "C"]
    assert [(f.symbol, f.error) for f in result.failures] == [
        ("B", "receiver clock moved backwards during snapshot"),
    ]


def test_snapshot_values_allow_numeric_scalars_but_not_truth_flags():
    from decimal import Decimal

    import numpy as np

    assert len(evidence(Decimal("99.0"), np.float64(101), np.int64(100)).evidence) == 1
    assert evidence(np.bool_(True), 101, 100).failures[0].required
