"""bStocks alpha primitives."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from math import isfinite
from numbers import Real
from typing import Any


def reference_basis(token_price: float, reference_price: float) -> float:
    """Return token/reference relative basis as a decimal fraction."""
    if reference_price <= 0:
        raise ValueError("reference_price must be positive")
    return token_price / reference_price - 1.0


def reference_basis_bps(token_price: float, reference_price: float) -> float:
    """Return token/reference basis in basis points."""
    return reference_basis(token_price, reference_price) * 10_000.0


@dataclass(frozen=True, slots=True)
class BasisQuote:
    bid: float
    ask: float
    reference: float
    mid: float
    spread_bps: float
    basis_bps: float
    long_edge_bps: float
    short_edge_bps: float


def _price(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (Real, Decimal, str)):
        raise TypeError("invalid bStocks price")
    try:
        price = float(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError("invalid bStocks price") from None
    if not isfinite(price) or price <= 0:
        raise ValueError("invalid bStocks price")
    return price


def book_prices(bid_price: Any, ask_price: Any) -> tuple[float, float]:
    bid, ask = _price(bid_price), _price(ask_price)
    if ask < bid:
        raise ValueError("crossed bStocks book")
    return bid, ask


def quote_basis(bid_price: Any, ask_price: Any, reference_price: Any) -> BasisQuote:
    """Use the same finite book and reference calculations at capture and review."""
    bid, ask = book_prices(bid_price, ask_price)
    ref = _price(reference_price)
    mid = (bid + ask) / 2.0
    spread = (ask - bid) / mid * 10_000.0
    basis = reference_basis_bps(mid, ref)
    long_edge = (ref / ask - 1.0) * 10_000.0
    short_edge = (bid / ref - 1.0) * 10_000.0
    if not all(isfinite(value) for value in (mid, spread, basis, long_edge, short_edge)):
        raise ValueError("non-finite bStocks quote calculation")
    return BasisQuote(bid, ask, ref, mid, spread, basis, long_edge, short_edge)
