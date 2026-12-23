"""Synthetic archive and transport faults. The separate CLI requires the real pinned driver."""

import asyncio
import json
import sys
from dataclasses import replace
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def app(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    import verify_p2_projection

    return verify_p2_projection


@pytest.fixture
def transport(app, monkeypatch):
    """Only replace persistence and search. Keep the real archive, dates and verifier."""
    graph = app.graph
    drivers = []

    class Driver:
        def __init__(self, url):
            assert url == ":memory:"
            self.closed = False
            drivers.append(self)

        async def close(self):
            self.closed = True

    async def populate(driver, items):
        driver.edges = [
            SimpleNamespace(
                uuid=key, name=role.value, source_node_uuid=graph.GROUP, target_node_uuid=key,
                group_id=graph.GROUP, fact=f"paragraph-{n}", expired_at=None, invalid_at=None,
                created_at=link.available_at, valid_at=link.published_at,
                attributes={"version_id": link.content_sha256, "family": link.source_family,
                            "source_uuid": graph.GROUP, "target_uuid": key},
            )
            for key, (link, n, role) in items.items()
        ]

    async def fetch(driver, at, *, publication_only=False):
        return [e for e in driver.edges if (e.valid_at if publication_only else e.created_at) <= at]

    monkeypatch.setitem(sys.modules, "graphiti_core.driver.relate_driver",
                        SimpleNamespace(RelateDriver=Driver))
    monkeypatch.setattr(graph, "populate", populate)
    monkeypatch.setattr(graph, "fetch_edges", fetch)
    monkeypatch.setattr(app, "version", graph.PACKAGES.__getitem__)
    return drivers


def test_same_archive_cutoffs_history_conflict_and_rebuild(app, transport):
    result = asyncio.run(app.verify(None))
    assert result["rebuild_equal"] and len(transport) == 2 and all(d.closed for d in transport)
    assert len({e.uuid for d in transport for e in d.edges}) == 4
    first, second = result["versions"]
    assert first["version"] == second["supersedes"]
    frames = result["frames"]
    assert [f["publishedOnly"] for f in frames] == [4] * 4
    assert [f["known"] for f in frames] == [0, 2, 2, 4]
    assert [f["roll_available"] for f in frames] == [False, True, True, False]
    assert frames[-1]["count_status"] == "conflict"
    assert frames[1]["active"] == frames[2]["active"]
    assert [f["history"] for f in frames] == [[], [], [], [first["version"]]]
    for frame, version in zip(frames[1::2], result["versions"], strict=True):
        assert frame["cutoff"] == version["available_at"] == version["recorded_at"]
        assert [h["paragraph"] for h in frame["active"]] == [1, 2]
        assert {h["version"] for h in frame["active"]} == {version["version"]}
        assert {h["family"] for h in frame["active"]} == {"synthetic.example"}
    assert not any(s in json.dumps(result) for s in ("Alex", "federal-reserve", app.FIXTURE))


@pytest.mark.parametrize("fault", ["fact", "expired", "endpoint", "role", "missing", "early"])
def test_corrupt_driver_responses_fail_and_close(app, transport, monkeypatch, fault):
    fetch = app.graph.fetch_edges

    async def damaged(driver, at, *, publication_only=False):
        edges = await fetch(driver, at, publication_only=publication_only)
        if publication_only and fault == "missing":
            return edges[:-1]
        if not publication_only and fault == "early":
            return driver.edges
        if edges and not publication_only:
            edge = edges[0]
            if fault == "fact":
                edge.fact = "paragraph-99"
            elif fault == "expired":
                edge.expired_at = at
            elif fault == "endpoint":
                edge.attributes["target_uuid"] = edges[1].uuid
            elif fault == "role":
                edge.name = "SUPPORTS"
        return edges

    monkeypatch.setattr(app.graph, "fetch_edges", damaged)
    with pytest.raises(ValueError, match="inconsistent|premature"):
        asyncio.run(app.verify(None))
    assert len(transport) == 1 and transport[0].closed


@pytest.mark.parametrize("fault", ["stale_active", "missing_history"])
def test_correct_counts_cannot_mask_wrong_graph_references(app, transport, monkeypatch, fault):
    replay = app.graph.replay

    async def stale(*args, **kwargs):
        frames = await replay(*args, **kwargs)
        if fault == "stale_active":
            frames[-1]["active"] = frames[-2]["active"]
        else:
            frames[-1]["known_links"].pop(frames[-2]["active"][0]["id"])
        return frames

    monkeypatch.setattr(app.graph, "replay", stale)
    with pytest.raises(ValueError, match="direct retrieval"):
        asyncio.run(app.verify(None))


def test_superseded_backlink_still_checks_the_original_receipt(app, tmp_path, transport):
    archive = app.FomcArchive(app.AnalyticalCatalog(tmp_path / "clock.duckdb"))
    versions, roles = app._synthetic(archive)
    items = app.graph.citations(archive, versions, roles)
    driver = SimpleNamespace()
    asyncio.run(app.graph.populate(driver, items))
    key, (old, n, role) = next(iter(items.items()))
    shifted = replace(old, first_seen_at=old.first_seen_at - app.graph.TICK)
    assert shifted.available_at == old.available_at and old.content_sha256 == versions[0].version_id
    items[key] = shifted, n, role
    with pytest.raises(ValueError, match="backlink"):
        app.graph.verified_hits(
            archive, items, driver.edges, versions[1].available_at, uri=app.FIXTURE,
        )


def test_timeline_cannot_leak_a_successor_or_rewrite_history(app, tmp_path, monkeypatch):
    archive = app.FomcArchive(app.AnalyticalCatalog(tmp_path / "time.duckdb"))
    versions, roles = app._synthetic(archive)
    cutoff = versions[1].available_at
    view = app.fomc_timeline(archive, app.FIXTURE, cutoff)
    (old,) = view.history
    ref, vote = old.citations
    shifted = replace(ref.link, first_seen_at=ref.link.first_seen_at - app.graph.TICK)
    wrong = [
        replace(old, superseded_at=cutoff - app.graph.TICK),
        replace(old, citations=(replace(ref, link=shifted), vote)),
    ]
    for damaged in wrong:
        monkeypatch.setattr(app, "fomc_timeline", lambda *_, r=damaged: replace(view, history=(r,)))
        with pytest.raises(ValueError, match="timeline"):
            app._timeline(archive, app.FIXTURE, cutoff, versions, roles)
    early = versions[0].available_at - app.graph.TICK
    monkeypatch.setattr(app, "fomc_timeline", lambda *_: replace(view, as_of=early))
    with pytest.raises(ValueError, match="timeline"):
        app._timeline(archive, app.FIXTURE, early, [], roles)


def test_cannot_reuse_an_old_vote_when_the_new_tally_conflicts(app, tmp_path, monkeypatch):
    archive = app.FomcArchive(app.AnalyticalCatalog(tmp_path / "control.duckdb"))
    (old, new), _ = app._synthetic(archive)
    previous = app.cited_roll_call(archive, app.FIXTURE, old.available_at)
    monkeypatch.setattr(app, "cited_roll_call", lambda *_: previous)
    with pytest.raises(ValueError, match="roll call"):
        app._control(archive, new, new.available_at)


def test_mismatch_after_reopening_is_fatal(app, transport, monkeypatch):
    compare = app._compare

    async def changed(*args):
        frames, direct = await compare(*args)
        if len(transport) == 2:
            direct[-1] = None
        return frames, direct

    monkeypatch.setattr(app, "_compare", changed)
    with pytest.raises(ValueError, match="rebuilt"):
        asyncio.run(app.verify(None))


@pytest.mark.parametrize("missing", [True, False])
def test_unavailable_or_wrong_dependency_never_passes(app, monkeypatch, capsys, missing):
    def version(_):
        if missing:
            raise PackageNotFoundError("private")
        return "0.0.0"

    monkeypatch.setattr(app, "version", version)
    assert app.main(["--synthetic"]) == 1
    out, err = capsys.readouterr()
    assert not out and "private" not in err and "graphiti-core" in err and "0.32.1" in err


def test_invalid_arguments_and_body_never_echo_input(app, tmp_path, transport, capsys):
    private = tmp_path / "private.txt"
    private.write_bytes(b"<p>Confidential content.</p>")
    args = ["--body", str(private)]
    for wrong in ([], args * 2, [*args, "--synthetic"], [f"--help={private}"]):
        with pytest.raises(SystemExit) as exit_info:
            app.main(wrong)
        assert exit_info.value.code == 2
    assert app.main(args) == 1 and not transport
    out, err = capsys.readouterr()
    assert not out and "private" not in err and "Confidential" not in err
