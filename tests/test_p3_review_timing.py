"""Only synthetic pairs. Keep the report free of quotes, file paths and review decisions."""

import csv
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from quantos.decision.registration import ForecastJournal


@pytest.fixture
def cli(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import p3_review_timing

    return p3_review_timing


def pair(at, *, age=200, lag=100, delay=0, **changes):
    delta = datetime.fromisoformat(at) - datetime(1970, 1, 1, tzinfo=UTC)
    ms = delta // timedelta(milliseconds=1)
    return {
        "observed_at_utc": at, "observed_timestamp_ms": ms, "available_timestamp_ms": ms + delay,
        "symbol": "SPYBUSDT", "base_asset": "SPYB", "inferred_underlying_ticker": "SPY",
        "bid": 99.99, "ask": 100.01, "mid": 100, "spread_bps": 2, "reference_price": 101.5,
        "reference_timestamp_ms": ms - lag, "reference_lag_ms": lag, "external_calculation_id": 1,
        "book_age_ms": age, "reference_receive_age_ms": 50, "book_update_id": ms - age,
    } | changes


def write(tmp_path, *rows):
    path = tmp_path / "private.csv"
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    return path


def test_fall_back_late_publication_and_no_future_quote_in_first_limit(
    cli, tmp_path, capsys, monkeypatch
):
    monkeypatch.setattr(ForecastJournal, "__init__", lambda *a, **kw: pytest.fail("journal opened"))
    first = pair("2021-11-07T01:59:59.000123-04:00", lag=1200)
    before = cli.measure(write(tmp_path, first))["samples"][0]
    later = pair("2021-11-07T01:00:00.000456-05:00", delay=500, book_update_id="")
    path = write(tmp_path, first, later)
    raw = path.read_bytes()
    assert cli.main([str(path)]) == 0
    out, err = capsys.readouterr()
    assert not err and all(x not in out for x in ("private", "99.99", "101.5"))
    assert path.read_bytes() == raw and list(tmp_path.iterdir()) == [path]
    report = json.loads(out)
    assert report["csv_sha256"] == sha256(raw).hexdigest()
    assert report["scope"] == "historical_freshness_only"
    a, b = report["samples"]
    assert a == before and a["healthy_through"] == "2021-11-07T06:00:00.800000+00:00"
    assert a["review_upper_bound_us"] == 1_799_877
    assert b["available_at"] == "2021-11-07T06:00:00.500000+00:00"
    assert b["review_upper_bound_us"] == 2_300_000
    assert report["healthy_pairs"] == {
        "count": 2, "min_us": 1_799_877, "median_us": 2_049_938.5,
        "max_us": 2_300_000, "lt_1s": 0, "lt_2s": 1,
    }


def test_spring_forward_exact_age_limit_next_microsecond_and_zero_basis(cli, tmp_path):
    report = cli.measure(write(
        tmp_path,
        pair("2021-03-14T01:59:59-05:00", age=3000),
        pair("2021-03-14T01:59:59.000001-05:00", age=3000),
        pair("2021-03-14T03:00:00-04:00", lag=1000, reference_price=100),
        pair("2021-03-14T03:00:01-04:00", lag=1000, delay=2001),
    ))
    edge, past, zero, late = report["samples"]
    assert edge["status"] == "AT_BOUNDARY" and edge["review_upper_bound_us"] == 0
    assert edge["healthy_through"] == edge["available_at"] == "2021-03-14T06:59:59+00:00"
    assert past["health"] == ["STALE", "HEALTHY"] and past["status"] == "STALE"
    assert late["health"] == ["HEALTHY", "STALE"] and late["status"] == "STALE"
    assert zero["status"] == "ZERO_BASIS" and zero["freshness_us"] == 2_000_000
    assert all(row["review_upper_bound_us"] is None for row in (past, late, zero))
    assert report["healthy_pairs"]["lt_2s"] == 1
    assert report["healthy_nonzero_pairs"]["count"] == 1
    assert report["healthy_nonzero_pairs"]["median_us"] == 0


def test_unpublished_mixed_and_revised_pairs_never_inherit_a_visible_budget(cli, tmp_path):
    report = cli.measure(write(
        tmp_path,
        pair("2021-11-01T23:59:59Z"),
        pair("2021-11-02T00:00:00Z", lag=2000),  # older reference than row 1
        pair("2021-11-02T00:00:01Z", reference_receive_age_ms=101),
        pair("2021-11-02T00:00:02Z", delay=500),  # superseded at publication
        pair("2021-11-02T00:00:02.500Z", lag=600, age=700),
    ))
    first, mixed, hidden, obsolete, revision = report["samples"]
    assert first["healthy_through"] == "2021-11-02T00:00:01.800000+00:00"
    assert hidden["available_at"] is None
    assert obsolete["available_at"] == revision["available_at"]
    assert revision["capture_sequence"] == 5 and revision["review_upper_bound_us"] == 2_300_000
    for row in mixed, hidden, obsolete:
        assert row["status"] == "UNPAIRED"
        assert row["health"] is row["freshness_us"] is row["review_upper_bound_us"] is None


def test_bad_input_never_returns_a_partial_batch_or_private_fields(cli, tmp_path, capsys):
    valid = pair("2021-04-20T00:00:00Z")
    for invalid in [
        pair("2021-04-20T00:00:01Z", symbol="private"),
        pair("2021-04-20T00:00:01Z", book_age_ms="0.5"),
        pair("2021-04-20T00:00:01Z", bid=102),
        pair("2021-04-20T00:00:01Z", bid=""),
        pair("2999-01-01T00:00:00Z"),
    ]:
        assert cli.main([str(write(tmp_path, valid, invalid))]) == 1
        out, err = capsys.readouterr()
        assert not err and "private" not in out and json.loads(out).keys() == {"error"}


def test_input_limits_precede_registration(cli, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "register_basis_csv", lambda *a, **kw: pytest.fail("import started"))
    row = pair("2021-01-01T00:00:00Z")
    path = write(tmp_path, *[row] * (cli.MAX_ROWS + 1))
    assert path.stat().st_size <= cli.MAX_BYTES
    with pytest.raises(ValueError, match="batch size"):
        cli.measure(path)
    path.write_bytes(b"x" * (cli.MAX_BYTES + 1))
    with pytest.raises(ValueError, match="size"):
        cli.measure(path)

def test_no_reviewable_pairs_yields_no_timing_estimate(cli, tmp_path):
    path = write(tmp_path,
        pair("2021-01-01T00:00:00Z", age=3001),
        pair("2021-01-01T00:00:01Z", reference_price=100),
    )
    report = cli.measure(path)
    assert report["healthy_pairs"]["count"] == 1
    assert report["healthy_nonzero_pairs"] == {
        "count": 0, "min_us": None, "median_us": None,
        "max_us": None, "lt_1s": 0, "lt_2s": 0,
    }

def test_exact_decimal_midpoint_is_zero(cli, tmp_path):
    report = cli.measure(write(
        tmp_path, pair("2021-01-01T00:00:00Z", bid="720.06", ask="720.08", reference_price="720.07"),
        pair("2021-01-01T00:00:01Z", bid="720.06", ask="720.08", reference_price="720.071"),
    ))
    zero, nonzero = report["samples"]
    assert zero["status"] == "ZERO_BASIS" and zero["review_upper_bound_us"] is None
    assert nonzero["review_upper_bound_us"] == 2_800_000
    assert report["healthy_pairs"]["count"] == 2
    assert report["healthy_nonzero_pairs"]["count"] == 1


def test_missing_or_lossy_prices_in_hidden_rows_block_entire_batch(cli, tmp_path, capsys):
    valid = pair("2021-04-20T00:00:00Z")
    for bad in [
        pair("2021-04-20T00:00:01Z", bid="", reference_receive_age_ms=101),
        pair("2021-04-20T00:00:00Z", ask=""),
        pair("2021-04-20T00:00:01Z", lag=2000, reference_price=""),
        pair("2021-04-20T00:00:01Z", reference_price="100.00000000000000000001"),
    ]:
        assert cli.main([str(write(tmp_path, bad, valid))]) == 1
        assert json.loads(capsys.readouterr().out).keys() == {"error"}
    with pytest.raises(SystemExit) as caught:
        cli.main(["input", "/private/synthetic"])
    assert caught.value.code == 2
    assert "private" not in capsys.readouterr().err
