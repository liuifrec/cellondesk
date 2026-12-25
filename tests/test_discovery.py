import json
from dataclasses import asdict

import httpx
import pytest
from discovery_fixtures import CELLXGENE, CatalogFixture

from cellondesk.catalog_cache import CatalogCache, SearchBudget, SearchStats, SearchStopped
from cellondesk.discovery import DiscoveryService, SearchQuery, access_summary
from cellondesk.models import DatasetRecord
from cellondesk.sources.cellxgene_discover import DATASET_INDEX_URL, CellxGeneDiscoverClient
from cellondesk.sources.hubmap import (
    HuBMAPClient,
    resolve_dataset_type_filters,
    resolve_organ_filters,
)
from cellondesk.sources.ucsc_cellbrowser import UCSCCellBrowserClient


def test_ucsc_child_only_matches_and_cache_reuse(tmp_path):
    fixture = CatalogFixture()
    factory = fixture.factories(tmp_path)["ucsc"]
    with factory(SearchBudget()) as client:
        found = client.search_datasets(organ="kidney", organism="human", assay="RNAseq")
        assert [r.dataset_id for r in found] == ["unexpected-parent/nested/kidney-child"]
        record = found[0]
        assert record.reported_cell_count == 321
        assert record.organ == "kidney cortex"
        assert record.status is None  # publicly indexed does not establish publication
        assert record.asset_status == "advertised"
        assert record.provenance["lineage"] == ["unexpected-parent", "unexpected-parent/nested"]
        assert client.last_search.complete
    count = len(fixture.requests)
    with factory(SearchBudget()) as client:
        results = client.search_datasets(query="No child biology")
        assert results[0].organ is None
        assert results[0].reported_cell_count is None
        assert client.last_search.cache_hits == 4
    assert len(fixture.requests) == count


def test_hubmap_limit_does_not_skip_kidney_aliases_or_filter_late():
    fixture = CatalogFixture()
    with HuBMAPClient(transport=httpx.MockTransport(fixture.handler)) as client:
        results = client.search_datasets(organ="kidney", limit=2)
        assert [r.dataset_id for r in results] == ["LK-0", "RK-0"]
        assert client.last_search.matched == 6
        assert client.last_search.truncated
        assert client.last_search.complete
        assert all(r.reported_cell_count is None for r in results)
        assert results[0].donor_id == "HBM-DONOR"
        assert "not yet checked" in access_summary(results[0])
        assert results[0].acquisition_methods == ["HuBMAP CLT / Globus"]
        results = client.search_datasets(organ="kidney", query="RK-2", limit=1)
        assert results[0].dataset_id == "RK-2"
    assert {r.url.params["origin_samples.organ"] for r in fixture.requests} == {"LK", "RK"}


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Kidneys", ("LK", "RK")),
        ("Kidney (Left)", ("LK",)),
        ("rk", ("RK",)),
        ("lung", ("LL", "RL")),
        ("left lung", ("LL",)),
        ("liver", ("LV",)),
    ],
)
def test_hubmap_organ_aliases(name, expected):
    assert resolve_organ_filters(name) == expected
    assert "RNAseq" in resolve_dataset_type_filters("snRNA-seq")


def test_hubmap_broad_fallback_does_not_stop_at_first_assay():
    calls = []

    def handler(request):
        params = request.url.params
        calls.append(dict(params))
        if "dataset_type" not in params:
            return httpx.Response(303)
        assay = params["dataset_type"]
        return httpx.Response(200, json=[{"uuid": assay, "dataset_type": assay}])

    with HuBMAPClient(transport=httpx.MockTransport(handler)) as client:
        client.search_datasets(organ="kidney", limit=2)
        assert any(call.get("dataset_type") == "WGS" for call in calls)
        assert not client.last_search.complete
        assert client.last_search.matched > 2
        assert "not exhaustive" in " ".join(client.last_search.warnings)


def test_cellxgene_persistent_cache_ttl_refresh_and_no_stale_on_error(tmp_path):
    now = [1000.0]
    calls = []
    failing = [False]

    def handler(request):
        calls.append(request)
        if failing[0]:
            return httpx.Response(503)
        if request.headers.get("If-None-Match"):
            return httpx.Response(304)
        return httpx.Response(200, json=CELLXGENE, headers={"ETag": '"v1"'})

    cache = CatalogCache(tmp_path, ttl=60, clock=lambda: now[0])
    for query in ("kidney", "brain"):
        with CellxGeneDiscoverClient(transport=httpx.MockTransport(handler), cache=cache) as client:
            client.search_datasets(tissue=query)
    assert len(calls) == 1
    now[0] += 61
    with CellxGeneDiscoverClient(transport=httpx.MockTransport(handler), cache=cache) as client:
        result = client.search_datasets(tissue="kidney")
        assert client.last_search.revalidated == 1
        assert result[0].provenance["fetched_at"] == now[0]
        client.search_datasets(tissue="kidney", refresh=True)
        assert len(calls) == 3
        failing[0] = True
        with pytest.raises(httpx.HTTPStatusError):
            client.search_datasets(tissue="kidney", refresh=True)


def test_cache_recovers_corruption_and_enforces_response_bound(tmp_path, monkeypatch):
    cache = CatalogCache(tmp_path)
    path = cache._path(DATASET_INDEX_URL)
    path.write_text("invalid JSON")
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=CELLXGENE))
    ) as client:
        assert cache.get(client, DATASET_INDEX_URL, budget=SearchBudget(), stats=SearchStats())
        monkeypatch.setattr("cellondesk.catalog_cache.MAX_JSON_BYTES", 4)
        with pytest.raises(SearchStopped, match="safety limit"):
            cache.get(
                client, DATASET_INDEX_URL, budget=SearchBudget(), stats=SearchStats(), refresh=True
            )


def test_partial_source_failures_preserve_other_results_and_notices(tmp_path):
    fixture = CatalogFixture()
    factories = fixture.factories(tmp_path)
    factories["ucsc"] = lambda budget: UCSCCellBrowserClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(503)), budget=budget
    )
    updates = []
    results = DiscoveryService(factories=factories).search(
        SearchQuery(tissue="kidney", disease="normal"), on_source=updates.append
    )
    assert len(updates) == 3
    assert [len(result.records) for result in results] == [6, 1, 0]
    assert "503" in results[2].error
    assert not results[2].stats.complete
    assert results[0].notices[0].startswith("Disease")


def test_cold_warm_latency_cache_and_completeness_measurements(tmp_path):
    fixture = CatalogFixture()
    service = DiscoveryService(factories=fixture.factories(tmp_path / "cache"))
    cold = service.search(SearchQuery(tissue="kidney"))
    warm = service.search(SearchQuery(tissue="kidney"))
    expected = [
        {"LK-0", "LK-1", "LK-2", "RK-0", "RK-1", "RK-2"},
        {"cxg-kidney"},
        {"unexpected-parent/nested/kidney-child"},
    ]
    for results in (cold, warm):
        for outcome, identifiers in zip(results, expected):
            assert not outcome.error
            assert outcome.stats.complete
            assert {record.dataset_id for record in outcome.records} == identifiers
            assert outcome.elapsed_seconds >= 0
    assert sum(o.stats.requests for o in cold) == 7
    assert sum(o.stats.requests for o in warm) == 2  # HuBMAP is never catalog-cached
    assert sum(o.stats.cache_hits for o in warm) == 5
    artifact = {
        label: [
            {"source": o.source, "seconds": o.elapsed_seconds, **asdict(o.stats)} for o in results
        ]
        for label, results in (("cold", cold), ("warm", warm))
    }
    (tmp_path / "metrics.json").write_text(json.dumps(artifact, indent=2))


@pytest.mark.parametrize("bad_count", [None, -1, True, 2.5, "unknown"])
def test_missing_counts_not_fabricated(bad_count):
    payload = [{"dataset_id": "unknown", "title": "kidney", "cell_count": bad_count}]
    with CellxGeneDiscoverClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload))
    ) as client:
        record = client.search_datasets(query="kidney")[0]
    assert record.reported_cell_count is None
    assert record.dataset_type is None
    assert record.organism is None
    assert record.asset_status == "not_checked"
    assert DatasetRecord.model_validate(record.model_dump()) == record


def test_ucsc_limits_and_failed_branches_are_explicit(tmp_path):
    fixture = CatalogFixture()
    with UCSCCellBrowserClient(
        transport=httpx.MockTransport(fixture.handler), max_nodes=1
    ) as client:
        assert client.search_datasets(organ="kidney") == []
        assert not client.last_search.complete
        assert client.last_search.warnings


def test_cancelled_source_is_not_reported_as_complete(tmp_path):
    fixture = CatalogFixture()
    outcomes = DiscoveryService(factories=fixture.factories(tmp_path)).search(
        SearchQuery(tissue="kidney"), cancelled=lambda: True
    )
    assert all(outcome.error and not outcome.stats.complete for outcome in outcomes)
    assert fixture.requests == []


def test_source_deadline_is_not_a_complete_empty_result():
    budget = SearchBudget(seconds=-1)
    with HuBMAPClient(
        transport=httpx.MockTransport(lambda r: pytest.fail("network after deadline")),
        budget=budget,
    ) as client:
        assert client.search_datasets(organ="kidney") == []
        assert client.last_search.complete is False
        assert "time budget" in client.last_search.warnings[0]


def test_malformed_hubmap_payload_is_an_error():
    with HuBMAPClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"error": "oops"}))
    ) as client, pytest.raises(TypeError, match="unexpected"):
        client.search_datasets(organ="LK")


def test_duplicate_catalog_ids_and_missing_asset_urls_are_explicit():
    payload = [{"dataset_id": "one", "title": "Kidney", "assets": [{"format": "h5ad"}]}] * 2
    with CellxGeneDiscoverClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload))
    ) as client:
        records = client.search_datasets(query="kidney")
        assert len(records) == 1
        assert records[0].asset_status == "not_checked"
        assert not client.last_search.complete
        assert records[0].provenance["coverage"]["complete"] is False


def test_ucsc_catalog_cycles_terminate_with_an_integrity_warning():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"datasets": [{"name": "loop", "isCollection": True}]})

    with UCSCCellBrowserClient(transport=httpx.MockTransport(handler)) as client:
        assert client.search_datasets(organ="kidney") == []
        assert len(calls) == 2
        assert not client.last_search.complete
        assert "Cyclic" in client.last_search.warnings[0]


def test_cache_eviction_and_cached_byte_budget(tmp_path):
    cache = CatalogCache(tmp_path, max_disk_bytes=300)
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"label": "value"}))
    with httpx.Client(transport=transport) as client:
        for i in range(3):
            cache.get(
                client, f"https://example.org/{i}", budget=SearchBudget(), stats=SearchStats()
            )
        assert sum(path.stat().st_size for path in tmp_path.glob("*.json")) <= 300
        budget = SearchBudget()
        budget.metadata_bytes = 128 * 1024 * 1024
        with pytest.raises(SearchStopped, match="128 MiB"):
            cache.get(client, "https://example.org/2", budget=budget, stats=SearchStats())


def test_dataset_html_report_retains_discovery_scope_warning():
    from cellondesk.report import render_html_report

    record = DatasetRecord(
        source="HuBMAP",
        dataset_id="one",
        title="Kidney",
        provenance={"coverage": {"complete": False, "truncated": True}},
    )
    html = render_html_report([record])
    assert "Search coverage is partial" in html
    assert "distributions describe returned records only" in html


def test_keyword_kidney_uses_both_hubmap_organs_without_literal_titles(tmp_path):
    fixture = CatalogFixture()
    original = fixture.handler

    def handler(request):
        if "hubmap" not in request.url.host:
            return original(request)
        fixture.requests.append(request)
        organ = request.url.params["origin_samples.organ"]
        return httpx.Response(200, json=[{"uuid": organ, "title": "Atlas", "organ": organ}])

    fixture.handler = handler
    outcomes = DiscoveryService(factories=fixture.factories(tmp_path)).search(
        SearchQuery(keyword="  KIDNEY  ")
    )
    assert [[r.dataset_id for r in o.records] for o in outcomes] == [
        ["LK", "RK"],
        ["cxg-kidney"],
        ["unexpected-parent/nested/kidney-child"],
    ]
    assert outcomes[0].stats.requests == 2
    first = outcomes[0].records[0]
    assert first.provenance["organ_aliases"] == ["LK", "RK"]
    assert "LK, RK" in first.provenance["search"]["filter_notices"][0]
    assert first.provenance["search"]["query"]["keyword"] == "  KIDNEY  "


def test_hubmap_visium_keyword_and_explicit_filters(tmp_path):
    fixture = CatalogFixture()
    service = DiscoveryService(factories=fixture.factories(tmp_path))
    service.search(SearchQuery(keyword="Visium", tissue="LK", sources=("hubmap",)))
    assert {r.url.params["dataset_type"] for r in fixture.requests} == {
        "Visium (with probes)",
        "Visium (no probes)",
    }
    assert {r.url.params["origin_samples.organ"] for r in fixture.requests} == {"LK"}
    fixture.requests.clear()
    service.search(SearchQuery(keyword="kidney", tissue="spleen", sources=("hubmap",)))
    assert [r.url.params["origin_samples.organ"] for r in fixture.requests] == ["SP"]


def test_source_specific_search_never_lists_unfiltered_catalogs(tmp_path):
    fixture = CatalogFixture()
    service = DiscoveryService(factories=fixture.factories(tmp_path))
    hubmap, cxg, ucsc = service.search(SearchQuery(disease="normal"))
    assert len(fixture.requests) == 1
    assert [r.dataset_id for r in cxg.records] == ["cxg-kidney"]
    for outcome in (hubmap, ucsc):
        assert outcome.skipped_reason
        assert not outcome.records and not outcome.stats.complete
    with pytest.raises(ValueError, match="Select CELLxGENE"):
        service.search(SearchQuery(cell_type="T cell", sources=("ucsc",)))
    assert len(fixture.requests) == 1


def test_ucsc_cold_search_prioritizes_matching_leaves_and_collections():
    paths = []

    def handler(request):
        paths.append(request.url.path)
        if request.url.path == "/dataset.json":
            rows = [
                {"name": "other", "isCollection": True},
                {"name": "kidney-parent", "isCollection": True},
                {"name": "simple", "tissue": "Kidney", "sampleCount": 3},
            ]
        elif request.url.path == "/kidney-parent/dataset.json":
            rows = [{"name": "kidney", "sampleCount": 2}]
        else:
            raise SearchStopped("Synthetic timeout on unrelated branch")
        return httpx.Response(200, json={"datasets": rows})

    with UCSCCellBrowserClient(transport=httpx.MockTransport(handler)) as client:
        results = client.search_datasets(query="kidney")
        assert [r.dataset_id for r in results] == ["simple", "kidney-parent/kidney"]
        assert paths == ["/dataset.json", "/kidney-parent/dataset.json", "/other/dataset.json"]
        assert results[0].organ == "Kidney"
        assert not client.last_search.complete


def test_cellxgene_feed_can_use_remaining_source_budget():
    def handler(request):
        assert 10 < request.extensions["timeout"]["read"] <= 25
        return httpx.Response(200, json=CELLXGENE)

    with CellxGeneDiscoverClient(
        transport=httpx.MockTransport(handler), budget=SearchBudget(25)
    ) as client:
        assert client.search_datasets(tissue="kidney")[0].dataset_id == "cxg-kidney"


def test_cellxgene_timeout_index_preserves_filters_and_checks_version_only_on_request(tmp_path):
    from cellondesk.sources.cellxgene_discover import DISCOVER_INDEX_URL

    dataset = "20000000-0000-0000-0000-000000000001"
    version = "30000000-0000-0000-0000-000000000002"
    entry = {
        "id": version,
        "published": True,
        "is_valid": True,
        "tombstone": False,
        "explorer_url": f"https://cellxgene.cziscience.com/e/{dataset}.cxg/",
        "name": "Kidney",
        "tissue": [{"label": "kidney"}],
        "cell_count": 71,
        "organism": [{"label": "Homo sapiens"}],
        "assay": [{"label": "Visium"}],
        "disease": [{"label": "normal"}],
        "cell_type": [{"label": "T cell"}],
        "dataset_assets": [{"dataset_id": version, "filetype": "H5AD", "s3_uri": "s3://internal"}],
    }
    calls = []
    status = 200

    def handler(request):
        calls.append(request)
        if str(request.url) == DATASET_INDEX_URL:
            raise httpx.ReadTimeout("slow catalog")
        if str(request.url) == DISCOVER_INDEX_URL:
            variants = [
                {"published": False},
                {"is_valid": False},
                {"tombstone": True},
                {"id": "../other"},
                {"explorer_url": "https://example.org/other"},
                {"disease": [{"label": "unsupported"}]},
                {"tissue": [{"label": "skin"}]},
                {"assay": [{"label": "ATAC-seq"}]},
                {"organism": [{"label": "mouse"}]},
                {"cell_type": [{"label": "B cell"}]},
            ]
            return httpx.Response(200, json=[*(entry | change for change in variants), entry])
        assert request.method == "HEAD"
        assert str(request.url) == f"https://datasets.cellxgene.cziscience.com/{version}.h5ad"
        return httpx.Response(status, headers={"content-length": "1024"})

    with CellxGeneDiscoverClient(
        transport=httpx.MockTransport(handler), cache=CatalogCache(tmp_path)
    ) as client:
        rows = client.search_datasets(
            tissue="kidney",
            organism="human",
            disease="normal",
            cell_type="T cell",
            modalities=("spatial_transcriptomics",),
            query="kidney",
        )
        assert len(rows) == 1 and len(calls) == 2
        record = rows[0]
        assert record.dataset_id == dataset and record.raw["dataset_version_id"] == version
        assert record.reported_cell_count == 71
        assert record.asset_status == "not_checked"
        assert record.provenance["metadata_url"] == DISCOVER_INDEX_URL
        assert not record.provenance["coverage"]["complete"]
        assert "without collection names" in client.last_search.warnings[0]
        assets = client.resolve_assets(record)
        assert len(assets) == 1 and assets[0].is_h5ad and assets[0].size_bytes == 1024
        status = 404
        assert client.resolve_assets(record) == []
        record.raw["dataset_assets"][0]["dataset_id"] = "different-version"
        assert client.resolve_assets(record) == []
        assert len(calls) == 4
        cached = client.search_datasets(tissue="kidney", disease="normal")
        assert cached and len(calls) == 4
        assert client.last_search.cache_hits == 1 and not client.last_search.complete
        client.search_datasets(tissue="kidney", refresh=True)
        assert len(calls) == 6 and str(calls[4].url) == DATASET_INDEX_URL


def test_cellxgene_cancelled_feed_does_not_start_index_request():
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout("cancel during timeout")

    with (
        CellxGeneDiscoverClient(
            transport=httpx.MockTransport(handler),
            budget=SearchBudget(cancelled=lambda: bool(calls)),
        ) as client,
        pytest.raises(SearchStopped, match="cancelled"),
    ):
        client.search_datasets(tissue="kidney")
    assert len(calls) == 1
