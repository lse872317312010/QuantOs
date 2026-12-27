# QuantOs

## 项目宪法与开发入口

[CONSTITUTION.md](CONSTITUTION.md) 是仓库内部最高项目规范。修宪提案按主线现行 C15 审核，合入默认分支后生效。开发前阅读 [AGENTS.md](AGENTS.md) 与 [CONTRIBUTING.md](CONTRIBUTING.md)，按 [ROADMAP.md](ROADMAP.md) 的验收顺序推进。

主线是 **证据 → 可证伪假设 → 事前预测 → 验证 → 案例记忆 → 人工判断**。不重造通用基础设施，不默认自动交易，不将 CI 通过或历史曲线视为稳定收益证明。宪法和 PR 模板不等于已经启用 GitHub 服务端保护，也不代表实时服务已经运行。

QuantOs is a **human-in-the-loop market analysis and decision-support platform**.

The system is designed to help a person answer:

- what is happening in the market;
- what changed materially;
- which instruments or themes deserve attention;
- what evidence supports or contradicts an idea;
- what risks, blockers and invalidation conditions matter;
- how an idea interacts with portfolio context;
- what should be watched next.

QuantOs may rank, compare, warn and explain. **The human remains the final decision-maker.**
Automatic order submission and autonomous capital allocation are not the product priority.

## 币安实时 K 线与成交量

在 Python 3.12 虚拟环境中从仓库根目录启动本地行情页。

    python -m pip install -e '.[chart]'
    quantos-chart --symbol BTCUSDT --interval 1m

打开 `http://127.0.0.1:8765/`。TradingView Lightweight Charts™ 展示币安现货 K 线和成交量。点击左上角切换 USDT 交易对，选择 1 分钟到日线的六种周期。点「运行回测」可用 Backtrader 对比双均线与买入持有，查看成交标记、权益曲线和明细。

图下方显示本次连接的推送次数、收盘次数和最近延迟。可在回测前点「保存行情快照」，用同一窗口的[已收盘量价与报告逐根核对](docs/research/replay-verification.md#另存行情快照)。

页面仅订阅公开行情，无需 API 密钥。回测只用已收盘数据，关闭终端前按 Ctrl+C 停止。参阅[行情来源、断线处理和回测复核](docs/research/021-tradingview.md)。

## Architecture

[系统架构图与模块职责](docs/architecture/system-platform.md)说明两条路径如何共用同一套来源和证据。

| 路径 | 当前能力 | 下一项验收 |
| --- | --- | --- |
| 人工审阅 | 可[按时点回查声明与反证](docs/architecture/p2-acceptance.md)，在[工作台](docs/architecture/p3-workspace.md)核对单标的假设、候选、证据和风险。 | [真实调查卡](docs/research/020-p3-hypothesis.md)需要单独的人工审核记录。 |
| 投资学习 | SQLite 事前登记支持幂等重试、追加修订、撤回和恢复。合成演练覆盖了从审阅到登记的过程。 | 等待有效的真实候选和对该版本预测的明确审核。 |

P0、[P1](docs/architecture/p1-acceptance.md) 和 [P2](docs/architecture/p2-acceptance.md) 已由所有者验收。P2 限于五份已知声明和合成修订的离线复核。下一门槛为 P3「可证伪假设与持久化事前登记」，见[路线图](ROADMAP.md)。

## Core packages

    src/quantos/             platform core
    src/quantos/data/        analytical data plane: identity, provenance, quality, as-of queries
    src/bstocks_alpha/       first market + research vertical: Binance bStocks

The `bstocks_alpha` package is intentionally a **provider**, not the platform boundary. Future
markets, research models, risk providers and portfolio providers should plug into the generic
QuantOs contracts.

## Analytical data plane

QuantOs now includes the first platform-wide data layer:

- canonical `Instrument`, `DataSource`, `MarketEvent` and `MarketSnapshot` contracts;
- explicit event-time vs receive-time semantics;
- DuckDB-backed source and instrument registry;
- registered Parquet datasets rather than a custom storage engine;
- freshness/completeness quality reports;
- point-in-time `query_as_of` semantics;
- multi-source snapshot assembly with no future-data leakage;
- a bStocks adapter that splits the existing paired collection into independently registered book
  and reference-price Parquet sources.

Register an existing collection with:

    bstocks-register-data --input data/stream_basis.csv

The catalog is intentionally local-first and lightweight. It can later be replaced or supplemented
by larger infrastructure without changing the analytical contracts.

## Evidence plane

QuantOs can now assemble several independent evidence domains for the same instrument:

- data-quality evidence derived from source freshness/completeness;
- top-of-book liquidity evidence;
- generic scalar regime classification;
- generic z-score anomaly evidence;
- bStocks book/reference microstructure evidence;
- bStocks Research 008 promotion state as strategy evidence.

`EvidenceEngine` runs providers independently and records provider failures rather than discarding
other valid evidence. This keeps the analyst view usable when one optional model or source is down.

## Risk and portfolio context

QuantOs now has a risk layer that is independent from signal generation:

- point-in-time `PortfolioSnapshot` and `Position` analytical contracts;
- portfolio weight and gross-exposure context;
- data-quality risk and hard blockers;
- liquidity spread warnings / blockers;
- concentration warnings / blockers;
- conservative `RiskEngine` aggregation that preserves the worst risk dimension and all blockers.

This means a strong directional or strategy Evidence item can later be downgraded or blocked without
rewriting the underlying provider.

## Current implemented vertical slice

The first complete vertical slice is Binance bStocks / tokenized-equity basis research.

It currently provides:

1. official Binance market discovery and WebSocket collection;
2. book/reference-price basis features;
3. executable forward-return research;
4. cost sensitivity and chronological holdout;
5. date-clustered bootstrap uncertainty;
6. threshold stability and Benjamini-Hochberg FDR control;
7. repeated walk-forward out-of-sample validation;
8. machine-readable research promotion states.

The existing bStocks evidence providers expose paired quotes and time-stamped research promotion results to the review workspace.
These are implemented research capabilities, not evidence of a continuously deployed service or
validated investment performance. See the acceptance gates in `ROADMAP.md`.

### Backtrader · 本地策略回测

单标的 OHLC 历史探索。比较双均线或 CSV 中自定义持仓与买入持有，输出含费用、滑点、回撤和未成交信号的完整账目。仅模拟，不访问交易账户。

    python -m pip install -e '.[backtest]'
    quantos-backtest --input examples/backtrader_demo.csv --output sma.json
    quantos-verify-replay --input examples/backtrader_demo.csv --report sma.json

参阅[样例、时间格式与验证边界](docs/research/013-backtrader.md)。双均线可调整短期、长期窗口。自定义信号用 `--strategy target`。添加 `--compare-costs` 可对比零成本、当前和双倍成本，保留每档成交和失败原因。用[离线复算工具](docs/research/replay-verification.md)核对原始 CSV 与完整报告。若核对图表下载，请加 `--require-chart`。

### Quick research run

    python -m venv .venv
    source .venv/bin/activate
    pip install -e '.[dev,research]'

    bstocks-scan --no-write
    bstocks-stream --symbols SPYBUSDT,NVDABUSDT --duration-seconds 60
    bstocks-analyze --input data/stream_basis.csv

For a bounded check of automatic reception, choose a new CSV path and run
`bstocks-stream --symbols SPYBUSDT --duration-seconds 180 --check-receipts --csv data/check.csv`.
Read the [per-symbol receipt report](docs/research/002-websocket-collection.md#checking-reception)
to distinguish accepted updates, written pairs and the freshness of the final sample.

Important outputs include:

    data/research/forward_outcomes.parquet
    data/research/bootstrap_ci.csv
    data/research/threshold_stability.csv
    data/research/walk_forward_summary.csv
    data/research/promotion_gate.csv

These are evidence artifacts, not trading instructions.

### Review archived runs for duplicate quote keys

With the `research-core` extra installed, point the audit at one or more existing
`bstocks-analyze` output directories. Save the JSON in a separate location.

    bstocks-audit-quote-keys archive/run-a archive/run-b > quote-audit.json

Each directory is examined independently in argument order. The command reads its
`signals.parquet`, the rows retained before horizon expansion, and identifies repeated
`(symbol, observed_timestamp_ms)` pairs. Repeating a key three times counts as one
duplicate key, three participating rows and two surplus rows. Two symbols can share a
millisecond. For each repeated key the command compares bid, ask, mid and basis in bps.
Two distinct complete observations establish a conflict. Agreement requires complete
finite values in every row. The remaining groups have unknown quote differences.

Each readable snapshot is identified by its SHA-256. Missing, empty, mislabeled, corrupt
or changing input produces an unverified result. The JSON contains aggregate counts and
file hashes. To match a batch to its source, retain the input directory order. Exit 0
means every supplied table has unique keys, 1 means duplicates were found and every
table was readable and verifiable, and 2 means at least one table could not be verified.
The report describes the retained rows only. Measuring changes to old returns requires
the original observations, historical settings and a separately versioned replay.

## Platform priorities

优先完成可信的持续学习闭环，而不是同时扩大框架、市场或执行深度。复用现有平台，按 `ROADMAP.md` 的 P0–P6 顺序推进：正确性 → 一类获准资料 → 时序记忆 → 研究与登记 → 可复现验证 → 到期案例 → 有证据的扩展。

[P3 复核记录](docs/architecture/p3-review.md)区分了真实调查、合成演练和待验收事项。当前没有用留存行情补登预测。

## Design rules

[CONSTITUTION.md](CONSTITUTION.md) governs these rules; implementation details may evolve through
reviewed ADRs without silently weakening the constitution.

- upstream-first: do not rebuild mature infrastructure;
- point-in-time correctness: no future-data leakage;
- evidence provenance: every conclusion must be traceable;
- risk can veto: blockers are first-class outputs;
- missing data reduces confidence instead of creating false certainty;
- modular monolith first, services only when scale or isolation requires them;
- no core module may require order execution to be useful.

## Non-goals for the core

Do not implement custom versions of:

- exchange authentication/signing;
- generic REST/WebSocket transports;
- matching engines;
- OMS/order lifecycle;
- generic event buses;
- generic backtest engines;
- generic portfolio optimizers;
- performance metric libraries.

If an upstream lacks one market-specific field, add the thinnest adapter possible.

## Development

Python 3.12+ is recommended.

    pip install -e '.[dev,research-core]'
    ruff check .
    pytest -q

The repository includes a Codespaces devcontainer.

## Documentation

Governance:

- [项目宪法](CONSTITUTION.md)
- [AI 开发规则](AGENTS.md)
- [贡献与验收](CONTRIBUTING.md)
- [PR 审查模板](.github/PULL_REQUEST_TEMPLATE.md)

Architecture:

- [系统架构与记录职责](docs/architecture/system-platform.md)
- [学习协议与验证流程](docs/architecture/continuous-learning.md)

### P1 本地核验

在保管原件的机器运行 `python tools/review_p1.py --originals data/p1-fomc`。查看[分项报告、补充材料和人工抽查表](docs/architecture/p1-acceptance.md)。历史原件缺失时仍可分别核对已有正文与现场包。

- [按 11 月 30 日的共同截止点核对声明原件和配对行情](docs/research/014-p1-pair-replay.md)
- [从已保存的引用找回声明原段](docs/architecture/p1-fomc-citations.md)
- [用 12 月实测包核对静止报价、接收时钟和连接记录](docs/research/015-p1-stream-replay.md)

### P2 离线复验

用另行保存的 [P1 声明片段](docs/research/016-fomc-cited-roll-call.md#离线复验决定与反对意见)和四份已知声明的原始评测包，核对可用时刻、集体决定、反对方案及原评测失败。按[清单](docs/research/019-fomc-offline-review.md)核实输入摘要。两种输入均不会写入仓库。

```bash
PYTHONPATH=src python tools/review_p2.py --body /path/to/p1-fomc-body.txt --cohort /path/to/p2-fomc-2025-h2.zip
```

成功退出说明固定材料复核完成。使用本次读入时钟。各份材料曾参与开发，原评测漏检仍保留。可另在隔离环境[重建 Graphiti 投影](docs/research/009-graphiti-asof.md#同一份归档与直接检索逐项对照)。

### P3 离线复验

第一条命令仅用内置合成输入和临时 SQLite 库，核对首版、修订、撤回及备份。第二条需要获准的[固定声明片段和配对行情包](docs/research/020-p3-hypothesis.md)。原件缺失时退出码为 2。

```bash
PYTHONPATH=src python tools/probe_p3_registration.py
PYTHONPATH=src python tools/review_p3.py --body /path/to/p1-fomc-body.txt --stream /path/to/p1-spybusdt-20261212.zip
```

第二条命令应得到 `INVESTIGATE`。声明在本次临时库可见时，盘口和参考价都已过期。工具不产生预测、审批凭证或评分。

已保留首版 JSON 和 Markdown 的审核者，可[生成本地审阅页并核对独立意见](docs/architecture/p3-review.md#给首版留下独立意见)。页面无默认选择，意见不进入预测登记库。另可[测算历史配对行情还剩多少审核时间](docs/research/p3-review-timing.md)。

Architecture decisions:

- `docs/decisions/0001-upstream-first.md`
- `docs/decisions/0002-human-in-the-loop-platform.md`

Current research vertical:

- `docs/research/001-reference-basis.md`
- `docs/research/002-websocket-collection.md`
- `docs/research/003-forward-outcomes.md`
- `docs/research/004-costs-and-oos.md`
- `docs/research/005-date-cluster-bootstrap.md`
- `docs/research/006-threshold-stability-fdr.md`
- `docs/research/007-walk-forward-oos.md`
- `docs/research/008-research-promotion-gates.md`
