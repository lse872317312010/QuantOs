# Evidence plane

## Purpose

The evidence plane converts raw analytical state into small, auditable claims that can later be
combined by risk and decision-synthesis layers.

An Evidence object is not an order and is not, by itself, a recommendation.

## Provider boundary

Every provider implements the platform `EvidenceProvider` protocol:

    instrument + as_of + context -> Sequence[Evidence]

Providers should be narrow. Examples:

- data quality;
- liquidity;
- market regime;
- anomaly detection;
- one research model;
- one fundamental or event source.

`EvidenceEngine` executes providers independently. A provider exception is returned as an
`EvidenceFailure`; valid evidence from other providers remains available.

The generic liquidity, z-score and scalar regime providers require finite
numbers and reject boolean flags. They check thresholds at construction.
An invalid measurement or overflow in the midpoint, spread or z-score produces
a provider failure with the affected field name and no raw input. The engine
preserves the provider's required flag and the other observations.

Missing quotes or baselines, a finite nonpositive standard deviation, a
z-score below the configured magnitude and an absent regime metric still yield
no claim. The engine reports an empty result only for a required provider.

## Current domains

The platform currently supports:

- MARKET
- MICROSTRUCTURE
- STRATEGY
- REGIME
- RISK
- LIQUIDITY
- FUNDAMENTAL
- EVENT
- ANOMALY
- DATA_QUALITY
- PORTFOLIO

## Confidence

`confidence` is the provider's confidence that its own evidence is reliable, from 0 to 1. It is
not a probability that a trade will profit.

Examples:

- stale/unavailable data reduces data-dependent evidence confidence;
- a validated research gate can carry higher confidence than an unvalidated signal;
- an anomaly provider may scale confidence with anomaly magnitude.

Calibration against realized outcomes remains a separate roadmap item.

## Directional score

`directional_score` lies in [-1, 1]:

- positive: evidence favors upside/long direction;
- negative: evidence favors downside/short direction;
- zero: non-directional context, including liquidity, data quality and many regime facts.

The decision layer should never treat a high absolute score as sufficient without risk/context.

## bStocks vertical

The current bStocks vertical contributes two generic evidence providers:

1. `BStocksBasisEvidenceProvider` turns the current book/reference snapshot into microstructure
   evidence and an executable convergence direction.
2. `BStocksResearchGateEvidenceProvider` reads the Research 008 promotion table and attaches the
   applicable historical validation state as STRATEGY evidence.

This keeps "current opportunity" separate from "historical model evidence" while allowing them to
appear together in the same human-facing decision view.

### Reviewing one paired bStocks capture

For a review that depends on one sampled pair, both projections must come from the same
verified CSV. Check both registrations against the expected `capture_sha256` first, as in
the [historical pair check](../research/014-p1-pair-replay.md) and the
[session replay](../research/015-p1-stream-replay.md). A row number is local to a file.
A `MarketSnapshot` alone cannot authenticate the file.

The example takes a registered `catalog`, a canonical `instrument` and an aware `cutoff`.
Rebuild the snapshot for each review time. Pass `include_book_update_id=True` only for
a session known to contain update IDs. The REST pair can lack one.

```python
from bstocks_alpha.data_plane import paired_basis_queries
from bstocks_alpha.evidence import BStocksBasisEvidenceProvider
from quantos.data import SnapshotBuilder
from quantos.evidence import (
    DataQualityEvidenceProvider,
    EvidenceEngine,
    TopOfBookLiquidityEvidenceProvider,
)

snapshot = SnapshotBuilder(catalog).build(
    instrument, as_of=cutoff, sources=paired_basis_queries()
)
providers = (
    DataQualityEvidenceProvider(),
    TopOfBookLiquidityEvidenceProvider(bid_field="book.bid", ask_field="book.ask"),
    BStocksBasisEvidenceProvider(require_paired_capture=True),
)
engine = EvidenceEngine(providers, required_providers=tuple(p.name for p in providers))
batch = engine.collect(instrument=instrument, as_of=cutoff, context={"snapshot": snapshot})
```

The paired provider checks the UTC review time against the snapshot and both quality reports.
Both row numbers and both availability times must agree. The market event times may differ.
Evidence records the common `capture_sequence` and `capture_available_at`. The default
provider still accepts the historical flat fields.

Two individually healthy feeds can select different rows if one event clock regresses.
Reusing an older snapshot can also carry forward an obsolete health assessment. The paired
provider rejects both inputs. Registering it as required lets the existing analyst workspace
block the dependent review and retain the blocker in the journal. A fresh assessment that
finds stale quotes continues through the existing quality and risk rules.

The [offline integration test](../../tests/test_p1_review.py) adds a required FOMC paragraph,
checks the capture and statement availability boundaries, exercises missing or damaged inputs, and reads the
saved decision back. All prices and statement text in that test are synthetic.
