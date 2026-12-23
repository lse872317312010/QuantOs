"""Bounded P2 experiment. See docs/research/009-graphiti-asof.md for isolated setup."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from quantos.data import AnalyticalCatalog
from quantos.data.fomc import FomcArchive
from quantos.evidence.fomc import FomcStatementEvidenceProvider
from quantos.learning import EvidenceRole
from quantos.time import as_utc

URI = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm"
PUBLISHED = datetime(2026, 10, 28, 18, tzinfo=UTC)
BODY_SHA = "c1a58ed9cf669a729807068c3d0eb8c903a6886d25f78aa7c6a00534a2b2552b"
GROUP = "quantos-p2-probe"
LIMIT = 8
TICK = timedelta(microseconds=1)
PACKAGES = {"graphiti-core": "0.32.1", "relate-db": "1.0.1", "duckdb": "1.5.6"}


def load_inputs(archive, body_path):
    """Use new observation times, even for the already published P1 sample."""
    if body_path is not None:
        with body_path.open("rb") as f:
            body = f.read(1183)
        if sha256(body).hexdigest() != BODY_SHA:
            raise ValueError("expected the approved 1,182-byte P1 body")
        published = PUBLISHED
        statements = [body]
        roles = [{n: EvidenceRole.CONTEXT for n in (1, 2, 5)}]
    else:
        # A separate temporary catalog; no synthetic rows enter the P1 archive.
        published = datetime(2020, 1, 1, tzinfo=UTC)
        statements = [
            b"<p>Fixture A supports X.</p><p>Fixture B contradicts X.</p>",
            b"<p>Fixture A withdrawn.</p><p>Fixture B contradicts X.</p>",
        ]
        roles = [
            {1: EvidenceRole.SUPPORTS, 2: EvidenceRole.CONTRADICTS},
            {1: EvidenceRole.CONTEXT, 2: EvidenceRole.CONTRADICTS},
        ]
    versions = []
    for body in statements:
        current = archive.record(
            URI, body, published_at=published, first_seen_at=datetime.now(UTC),
            supersedes_version_id=versions[-1].version_id if versions else None,
        )
        if versions and current.available_at <= versions[-1].available_at:
            raise ValueError("fixture requires two distinct observation times")
        versions.append(current)
    return versions, roles


def citations(archive, versions, roles):
    """Resolve exact versions again for every rebuild. Keep raw text out of the graph."""
    items = {}
    for v, labels in zip(versions, roles, strict=True):
        for number, role in labels.items():
            provider = FomcStatementEvidenceProvider(archive, v.canonical_uri, number)
            link = provider.evidence_link(v.available_at, version_id=v.version_id)
            items[link.evidence_id] = (link, number, role)
    if len(items) != sum(map(len, roles)) or len(items) > LIMIT:
        raise ValueError("duplicate citation or probe capacity exceeded")
    return items


async def populate(driver, items):
    from graphiti_core.edges import EntityEdge
    from graphiti_core.nodes import EntityNode

    await EntityNode(uuid=GROUP, name="statement", group_id=GROUP).save(driver)
    for key, (link, number, role) in items.items():
        await EntityNode(uuid=key, name=f"paragraph-{number}", group_id=GROUP).save(driver)
        # Logical knowledge time, not wall-clock time of rebuilding the index.
        await EntityEdge(
            uuid=key, group_id=GROUP, source_node_uuid=GROUP, target_node_uuid=key,
            created_at=link.available_at, valid_at=link.published_at,
            name=role.value, fact=f"paragraph-{number}",
            attributes={"version_id": link.content_sha256, "family": link.source_family},
        ).save(driver)


async def fetch_edges(driver, cutoff, *, publication_only=False):
    from graphiti_core.search.search_filters import ComparisonOperator, DateFilter, SearchFilters

    bound = [[DateFilter(
        date=as_utc(cutoff), comparison_operator=ComparisonOperator.less_than_equal,
    )]]
    filters = SearchFilters(valid_at=bound) if publication_only else SearchFilters(created_at=bound)
    return await driver.search_ops.edge_bfs_search(
        driver, [GROUP], 1, filters, group_ids=[GROUP], limit=LIMIT + 1,
    )


def _check_edges(items, edges, cutoff, uri, *, publication_only=False):
    expected = {
        key for key, (link, _, _) in items.items()
        if (link.published_at if publication_only else link.available_at) <= cutoff
    }
    if len(edges) != len(expected) or {e.uuid for e in edges} != expected:
        raise ValueError("missing, duplicate, unexpected or premature edge")
    for edge in edges:
        link, number, role = items[edge.uuid]
        if (
            link.source_uri != uri or link.evidence_id != edge.uuid
            or edge.source_node_uuid != GROUP or edge.target_node_uuid != edge.uuid
            or edge.group_id != GROUP or edge.name != role.value
            or as_utc(edge.created_at) != link.available_at
            or as_utc(edge.valid_at) != link.published_at
            or edge.attributes.get("version_id") != link.content_sha256
            or edge.attributes.get("family") != link.source_family
            or edge.fact != f"paragraph-{number}"
            or edge.expired_at is not None or edge.invalid_at is not None
            or edge.attributes.get("source_uuid") != edge.source_node_uuid
            or edge.attributes.get("target_uuid") != edge.target_node_uuid
        ):
            raise ValueError("inconsistent citation metadata")


def verified_hits(archive, items, edges, cutoff, *, uri=URI):
    """Fail closed on incomplete projections, then resolve the authoritative revision."""
    cutoff = as_utc(cutoff)
    _check_edges(items, edges, cutoff, uri)
    if not edges:
        return []
    active = archive.as_of(uri, cutoff)
    hits = []
    for edge in edges:
        link, number, role = items[edge.uuid]
        # A superseded edge can still carry a wrong receipt time under the same ID.
        provider = FomcStatementEvidenceProvider(archive, uri, number)
        if provider.evidence_link(cutoff, version_id=link.content_sha256) != link:
            raise ValueError("archive backlink mismatch")
        if link.content_sha256 != active.version_id:
            continue
        hits.append({
            "id": edge.uuid, "role": role.value, "paragraph": number,
            "version": active.version_id, "family": link.source_family,
        })
    if not hits:
        raise ValueError("active revision missing from projection")
    return sorted(hits, key=lambda item: item["paragraph"])


async def replay(archive, versions, roles, *, include_links=False):
    from graphiti_core.driver.relate_driver import RelateDriver

    items = citations(archive, versions, roles)
    driver = RelateDriver(":memory:")
    try:
        await populate(driver, items)
        frames = []
        for v in versions:
            for cutoff in (v.available_at - TICK, v.available_at):
                unsafe = await fetch_edges(driver, cutoff, publication_only=True)
                known = await fetch_edges(driver, cutoff)
                _check_edges(items, unsafe, cutoff, v.canonical_uri, publication_only=True)
                hits = verified_hits(archive, items, known, cutoff, uri=v.canonical_uri)
                frames.append({
                    "cutoff": cutoff.isoformat(), "publishedOnly": len(unsafe),
                    "known": len(known), "active": hits,
                    "families": len({hit["family"] for hit in hits}),
                })
                if include_links:
                    # In-memory only, keyed by actual graph hits including history.
                    frames[-1]["known_links"] = {e.uuid: items[e.uuid] for e in known}
        return frames
    finally:
        await driver.close()


async def probe(body_path: Path | None):
    versions_used = {p: version(p) for p in PACKAGES}
    if versions_used != PACKAGES:
        raise RuntimeError(f"expected {PACKAGES}, found {versions_used}")
    with TemporaryDirectory() as folder:
        db = Path(folder) / "probe.duckdb"
        archive = FomcArchive(AnalyticalCatalog(db))
        versions, roles = load_inputs(archive, body_path)
        frames = await replay(archive, versions, roles)
        rebuilt = await replay(FomcArchive(AnalyticalCatalog(db)), versions, roles)
        if frames != rebuilt:
            raise ValueError("fresh projection differs from original")
        if body_path is None:
            # This fixture exercises the FOMC adapter but is not Fed evidence.
            for frame in frames:
                for hit in frame["active"]:
                    hit["family"] = "synthetic.example"
        return {
            "mode": "p1-offline-copy" if body_path else "synthetic",
            "versions": versions_used, "source": URI if body_path else "synthetic",
            "rebuildEqual": True, "frames": frames,
        }


if __name__ == "__main__":
    os.environ["GRAPHITI_TELEMETRY_ENABLED"] = "false"
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--body", type=Path, help="Approved P1 body only, never an HTML page")
    print(json.dumps(asyncio.run(probe(parser.parse_args().body)), indent=2))
