import csv
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import inf, nextafter
from zoneinfo import ZoneInfo

import polars as pl
import pytest

from bstocks_alpha.evidence import BStocksResearchGateEvidenceProvider
from bstocks_alpha.promotion import research_promotion_gate
from quantos.evidence import EvidenceEngine

NOW = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
CELL = {"horizon_s": 5, "market_session": "REGULAR", "preferred_side": "LONG", "threshold_bps": 10.0}
ROW = dict(CELL, research_state="RESEARCH_CANDIDATE", available_at=NOW.isoformat())


def reader(tmp_path, *rows):
    path = tmp_path / "promotion_gate.csv"
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return BStocksResearchGateEvidenceProvider(path)


def collect(provider, at=NOW, **fields):
    return provider.collect_evidence(instrument="X.BINANCE", as_of=at, context={**CELL, **fields})


@pytest.mark.parametrize(("field", "value"), [
    ("positive_oos_fold_rate", "inf"), ("positive_oos_fold_rate", "NaN"),
    ("positive_oos_fold_rate", "-0.1"), ("positive_oos_fold_rate", "1.00000000000000001"),
    ("mean_oos_daily_net_bps", "1e999"), ("median_oos_daily_net_bps", "-inf"),
    ("selected_folds", "1.5"), ("test_market_dates", "-1"), ("train_fdr_q_value", "NaN"),
    ("positive_oos_fold_rate", "0._75"),
])
def test_corrupt_metric_cannot_become_evidence(tmp_path, field, value):
    provider = reader(tmp_path, {**ROW, field: value})
    engine = EvidenceEngine((provider,), required_providers=(provider.name,))
    batch = engine.collect(instrument="X.BINANCE", as_of=NOW, context=CELL)
    assert not batch.evidence
    assert len(batch.failures) == 1 and batch.failures[0].required
    assert field in batch.failures[0].error


@pytest.mark.parametrize(("field", "query", "saved"), [
    ("horizon_s", 5.9, 5), ("horizon_s", Decimal("5.00000000000000001"), 5),
    ("horizon_s", True, 1), ("threshold_bps", True, 1), ("threshold_bps", "inf", "inf"),
])
def test_invalid_query_cannot_alias_a_research_cell(tmp_path, field, query, saved):
    provider = reader(tmp_path, {**ROW, field: saved})
    with pytest.raises(ValueError, match=field):
        collect(provider, **{field: query})


def test_only_exact_horizon_with_visible_time_can_supply_a_metric(tmp_path):
    provider = reader(
        tmp_path,
        dict(ROW, horizon_s="5.00000000000000000001", positive_oos_fold_rate=1),
        dict(ROW, horizon_s=7, available_at="bad", positive_oos_fold_rate="bad"),
        dict(ROW, horizon_s="5.0", positive_oos_fold_rate=0.75),
    )
    assert collect(provider, horizon_s="5")[0].confidence == 0.75
    assert collect(provider, horizon_s=6) == ()
    assert collect(provider, threshold_bps=nextafter(10.0, inf)) == ()
    bad = reader(tmp_path, dict(ROW, positive_oos_fold_rate="bad"))
    assert collect(bad, NOW - timedelta(microseconds=1)) == ()
    with pytest.raises(ValueError, match="ambiguous"):
        collect(reader(tmp_path, ROW, ROW))


@pytest.mark.parametrize("available_at", [
    None, "2026-11-01T06:30:00", "2026-11-01T06:30:00.000000001Z",
    "2026-11-01T07:30:00+00:60", "2026-11-01X06:30:00Z", "2026-02-29T06:30:00Z",
])
def test_invalid_availability_cannot_be_normalized_to_cutoff(tmp_path, available_at):
    with pytest.raises(ValueError, match="available_at"):
        collect(reader(tmp_path, dict(ROW, available_at=available_at)))


def test_generated_gate_preserves_scores_and_utc_visibility(tmp_path):
    threshold = pl.DataFrame([dict(
        CELL, stable_train_candidate=True, train_market_dates=20,
        train_mean_daily_net_bps=3.0, train_fdr_q_value=0.01,
    )])
    walk = pl.DataFrame([dict(
        CELL, selected_folds=4, test_market_dates=20, mean_oos_daily_net_bps=3.5,
        median_oos_daily_net_bps=3.0, positive_oos_fold_rate=0.75,
    )])
    path = tmp_path / "promotion_gate.csv"
    research_promotion_gate(threshold, walk).with_columns(
        available_at=pl.lit("2026-11-01T01:30:00.000000000-05:00"),
    ).write_csv(path)
    provider = BStocksResearchGateEvidenceProvider(path)
    repeated = NOW.astimezone(ZoneInfo("America/New_York"))
    assert collect(provider, repeated.replace(fold=0)) == ()
    assert collect(provider, NOW - timedelta(microseconds=1)) == ()
    item, = collect(provider, repeated)
    assert item.observed_at == item.available_at == NOW
    assert item.confidence == item.directional_score == 0.75
    assert type(item.metadata["selected_folds"]) is int
    assert item.metadata["train_fdr_q_value"] == 0.01


def test_sparse_gate_preserves_defaults_and_neutral_states(tmp_path):
    assert collect(reader(tmp_path, ROW))[0].confidence == 0.8
    short = reader(tmp_path, dict(ROW, preferred_side="SHORT", positive_oos_fold_rate=None))
    assert collect(short, preferred_side="SHORT")[0].directional_score == -0.8
    unknown = collect(reader(tmp_path, dict(ROW, research_state="UNKNOWN")))[0]
    assert (unknown.confidence, unknown.directional_score) == (0.1, 0.0)


def test_decimal_thresholds_that_collapse_to_the_same_float_do_not_alias(tmp_path):
    rounded = Decimal("10.000000000000000000001")
    provider = reader(tmp_path, dict(ROW, threshold_bps=rounded))
    assert collect(provider) == ()
    with pytest.raises(ValueError, match="threshold_bps"):
        collect(reader(tmp_path, ROW), threshold_bps=rounded)
    # Equivalent decimal forms are still one threshold.
    exact = reader(tmp_path, dict(ROW, threshold_bps="1e1", positive_oos_fold_rate=0.75))
    assert collect(exact, threshold_bps=Decimal("10.00"))[0].confidence == 0.75


def test_an_unknown_candidate_side_cannot_default_to_short(tmp_path):
    provider = reader(tmp_path, dict(ROW, preferred_side="HOLD"))
    assert collect(provider) == ()
    assert collect(provider, NOW - timedelta(microseconds=1), preferred_side="HOLD") == ()
    with pytest.raises(ValueError, match="preferred_side"):
        collect(provider, preferred_side="HOLD")
