"""Review one known SPYBUSDT capture and FOMC body offline. Never register a prediction."""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import review_p2
import verify_p1_fomc as statement
import verify_p1_stream as stream

from bstocks_alpha.data_plane import register_basis_csv
from bstocks_alpha.evidence import BStocksBasisEvidenceProvider
from quantos.contracts import DecisionState
from quantos.data import AnalyticalCatalog, DataQualityState, SnapshotBuilder
from quantos.data.fomc import FomcArchive
from quantos.decision import RuleBasedDecisionSynthesizer
from quantos.evidence import (
    DataQualityEvidenceProvider,
    EvidenceEngine,
    TopOfBookLiquidityEvidenceProvider,
)
from quantos.evidence.fomc import FomcStatementEvidenceProvider
from quantos.learning import HypothesisSpec
from quantos.risk import DataQualityRiskProvider, LiquidityRiskProvider, RiskEngine
from quantos.workspace import AnalystReviewEngine
from quantos.workspace.forecast import hypothesis_card

# Latest retained #62 batch, chosen by capture time. Recheck the inner pair too.
ZIP_BYTES = 5200
ZIP_SHA = "d6b4a3c65e1bf24dda56b3c0e6d70f2228a354004b288ea90017dac6c3a3d6ce"
BATCH = "2026-12-12"
INSTRUMENT = "SPYBUSDT.BINANCE"
SCOPE = "p3-offline-investigation-only"


def _hypothesis(links):
    return HypothesisSpec(
        hypothesis_id="spybusdt-absolute-basis-5s",
        version=1,
        registered_at=datetime.now(UTC),  # Only draft_at on the review card.
        instruments=(INSTRUMENT,),
        horizon_seconds=5,
        claim="在双路健康、基差非零的条件下，SPYBUSDT 的绝对基差在 5 秒后收窄。",
        mechanism="若偏离来自短时订单失衡，盘口更新可能令中间价靠近外部参考价。",
        signal_definition=(
            "盘口和参考价须来自同一次采样，登记时两路仍健康。用买一与卖一的均价"
            "除以参考价再减一，取绝对值。当前旧行情不触发信号。"
        ),
        benchmark="绝对基差维持起点不变。",
        falsification_rule=(
            "设实际登记时刻为 T，在 [T+5 秒，T+7 秒] 取同一标的首条采样，再核对双路健康和配对。"
            "首条不合格不得改选，缺失、冲突、尚未到期或结果不可用时不评分。"
            "合格时若绝对基差持平或扩大，本次收窄判断不成立。"
        ),
        counterarguments=(
            "参考价可能滞后，盘口和参考价也可能同时移动，偏离可持续或扩大。",
            "声明中有加息异议，维持利率并非一致意见。两种立场都不能证明短时基差方向。",
        ),
        evidence=links,
    )


def _market(root, data):
    path = root / "session.zip"
    path.write_bytes(data)
    checked = stream.verify(path)
    batch, csv, _, saved = stream._read(path)
    if batch.name != BATCH or checked["batch"] != BATCH:
        raise ValueError("wrong capture")
    capture = root / "paired.csv"
    capture.write_bytes(csv)
    catalog = AnalyticalCatalog(root / "market.duckdb")
    register_basis_csv(catalog, capture, output_dir=root / "parquet")
    sources = catalog.registered_sources()
    if len(sources) != 2 or any(
        item.source.metadata["capture_sha256"] != batch.csv_sha for item in sources.values()
    ):
        raise ValueError("capture changed")
    # The last manifest frame is a synthetic cutoff 30s after the last actual sample.
    return SnapshotBuilder(catalog), {
        "archive_sha256": ZIP_SHA,
        "batch": checked["batch"],
        "csv_sha256": batch.csv_sha,
        "log_sha256": batch.log_sha,
        "capture_sequence": batch.rows,
        "capture_available_at": saved["frames"][-2]["at"],
    }


def _review(root, body, seen, packet):
    builder, market = _market(root, packet)
    source = FomcArchive(AnalyticalCatalog(root / "statement.duckdb"))
    version = source.record(
        statement.URI, body, published_at=statement.PUBLISHED, first_seen_at=seen
    )
    review_p2._check_clocks(seen, [version])
    at = version.available_at
    paragraphs = tuple(FomcStatementEvidenceProvider(source, statement.URI, n) for n in (1, 2, 5))
    basis = BStocksBasisEvidenceProvider(require_paired_capture=True)
    providers = (
        DataQualityEvidenceProvider(),
        TopOfBookLiquidityEvidenceProvider(bid_field="book.bid", ask_field="book.ask"),
        basis,
        *paragraphs,
    )
    engine = AnalystReviewEngine(
        evidence_engine=EvidenceEngine(
            providers, required_providers=tuple(p.name for p in providers)
        ),
        risk_engine=RiskEngine((DataQualityRiskProvider(), LiquidityRiskProvider())),
        synthesizer=RuleBasedDecisionSynthesizer(),
    )
    snapshot = builder.build(INSTRUMENT, as_of=at, sources=stream.QUERIES)
    session = engine.review(
        instruments=(INSTRUMENT,),
        as_of=at,
        context_by_instrument={INSTRUMENT: {"snapshot": snapshot}},
    )
    (candidate,) = session.snapshot.candidates
    (pair,) = [e for e in candidate.evidence if e.source == basis.name]
    if (
        session.failures
        or session.snapshot.as_of != at
        or candidate.as_of != at
        or candidate.state is not DecisionState.INVESTIGATE
        or candidate.risk.blockers
        or "data quality is degraded" not in candidate.risk.warnings
        or [q.state for q in snapshot.quality] != [DataQualityState.STALE] * 2
        or pair.metadata["capture_sequence"] != market["capture_sequence"]
        or pair.metadata["capture_available_at"] != market["capture_available_at"]
    ):
        raise ValueError("expected a stale, non-candidate review of the final pair")

    # Only spend work on the policy comparison after confirming the expected pair.
    # This includes the T-1 microsecond controls and paragraph content digests.
    _, summary = review_p2._single_projection(source, version)
    links = tuple(p.evidence_link(at, version_id=version.version_id) for p in paragraphs)
    card = hypothesis_card(session, _hypothesis(links))
    if (
        card["state"] != candidate.state.value
        or card["forecast"] is not None
        or card["proposal_sha256"] is not None
    ):
        raise ValueError("expected an unregistered investigation")
    # Never export the raw session, quote values, provider diagnostics or local paths.
    fields = (
        "hypothesis",
        "draft_at",
        "as_of",
        "as_of_local",
        "state",
        "forecast",
        "proposal_sha256",
    )
    return {
        "card": {k: card[k] for k in fields},
        "market": {**market, "health": [q.state.value for q in snapshot.quality]},
        "policy": {
            key: summary["policy"][key]
            for key in ("scope", "query_bps", "positions", "stated_reason")
        },
        "statement": {
            "version": version.version_id,
            "attribution": version.attribution,
            "extraction": version.extraction_version,
            "citations": summary["citations"],
            "clock": "temporary_archive_this_run",
        },
        "rule_version": "spybusdt-absolute-basis-5s-v1",
        "origin": "development-proposal",
        "limitations": (
            "已知材料的离线研究提议，可能有后见偏差。未批准研究规则，未登记预测。"
            "声明仅作背景，无法推断发布当天的市场反应或投资效果。"
        ),
        "runtime_model": None,
        "runtime_prompt": None,
        "human_review": None,
    }


def review(*, body: Path | None = None, stream: Path | None = None) -> dict:
    # Reuse P2's bounded descriptor checks. Only verified in-memory copies reach the replay.
    def keep(data, _):
        return {"bytes": data, "read_at": datetime.now(UTC)}

    fragment = review_p2._check(body, statement.BODY_BYTES, statement.BODY_SHA, keep)
    packet = review_p2._check(stream, ZIP_BYTES, ZIP_SHA, keep)
    statuses = {"body": fragment["status"], "stream": packet["status"]}
    report = {"scope": SCOPE, "inputs": statuses}
    if set(statuses.values()) != {"verified"}:
        return {**report, "exit_code": 1 if "failed" in statuses.values() else 2}
    try:
        with TemporaryDirectory() as root:
            result = _review(Path(root), fragment["bytes"], fragment["read_at"], packet["bytes"])
        return {**report, "exit_code": 0, **result}
    except Exception:  # noqa: BLE001 - suppress private paths, source data and diagnostics
        return {**report, "exit_code": 1, "error": "review_failed"}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = review_p2._Parser(
        description=__doc__, allow_abbrev=False, add_help=argv in (["-h"], ["--help"])
    )
    parser.add_argument("--body", action="append", default=[], metavar="PATH")
    parser.add_argument("--stream", action="append", default=[], metavar="ZIP")
    try:
        args = parser.parse_args(argv)
        if any(len(v) > 1 or (v and not v[0].strip()) for v in (args.body, args.stream)):
            raise ValueError("invalid inputs")
    except ValueError:
        result = {"scope": SCOPE, "exit_code": 1, "error": "invalid_arguments"}
    else:
        result = review(
            body=Path(args.body[0]) if args.body else None,
            stream=Path(args.stream[0]) if args.stream else None,
        )
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    return result["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
