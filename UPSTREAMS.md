# Upstream matrix

QuantOs is upstream-first. The core repository should integrate mature libraries and official APIs
rather than reimplement generic infrastructure.

| Capability | Upstream | Policy |
|---|---|---|
| Binance Spot REST / WebSocket | `binance-sdk-spot` | Direct use |
| Candlestick, volume and replay charts | [TradingView Lightweight Charts™ 5.4.0](docs/research/021-tradingview.md) | Unmodified standalone bundle with attribution. Binance supplies OHLCV. Backtrader supplies simulated fills and equity. |
| Local chart delivery | [aiohttp.web](https://docs.aiohttp.org/en/stable/web.html) | Optional loopback UI and server-sent events. No hosted data or third-party chart feed. |
| bStocks reference price / exchangeInfo | Binance official Spot API/SDK | Direct use |
| US-equity trading calendar | `exchange_calendars` / XNYS | Direct use |
| Columnar analytics | Polars | Direct use |
| Local analytical query engine | DuckDB | Direct use |
| Temporal citation retrieval | [Graphiti 0.32.1 with Relate 1.0.1](docs/research/009-graphiti-asof.md) | Evaluated offline in an isolated process. DuckDB holds the authoritative versions. The optional in-memory graph can be rebuilt and discarded. |
| Immutable analytical datasets | Parquet / PyArrow | Direct use |
| Date-cluster percentile intervals, t-tests and FDR | SciPy / NumPy | Direct use on daily observations grouped by Polars |
| Automated factor research | RD-Agent / Qlib | Run upstream experiments when needed and link their versioned results to local hypotheses |
| Interactive data exploration | DuckDB SQL over local files; OpenBB for a future interactive workspace | Use the existing SQL engine today. Integrate a viewer only when the review workflow requires it |
| Probability scoring | scikit-learn metrics | Use standard scores when mature labels are available. QuantOs owns label eligibility, benchmarks and evidence links |
| Portfolio analysis / walk-forward CV | skfolio | Direct use where applicable |
| Single-instrument OHLC replay | [Backtrader 1.9.78.123](docs/research/013-backtrader.md) | Optional offline analysis with executable CLI and benchmark |
| Fast research/backtest exploration | VectorBT | Optional research tool |
| Event-driven execution validation | NautilusTrader | Optional downstream validation only |
| Execution-pattern reference | Hummingbot | Reference/reuse only if action adapters are added |

## Platform policy

Generic concerns that should normally come from upstreams:

- exchange authentication and transports;
- calendars;
- dataframe/query engines;
- statistical tests;
- portfolio metrics and optimization;
- generic cross-validation;
- generic backtest/execution engines;
- serialization / API frameworks;
- charting and dashboard primitives.

QuantOs-specific code should concentrate on:

- canonical decision/evidence/risk contracts;
- source normalization adapters;
- market-state semantics;
- evidence provenance;
- risk blockers;
- decision synthesis and ranking;
- cross-domain analytical workflows;
- human-facing explanations and decision history.

## Change rule

Before implementing infrastructure, search official APIs and mature upstream projects first. A new
generic infrastructure module requires an ADR explaining why existing upstream capability is
insufficient.
