import csv
import json

import pytest
from typer.testing import CliRunner

from cellondesk.catalog_cache import SearchStats
from cellondesk.cli import app
from cellondesk.discovery import DiscoveryService, SourceOutcome
from cellondesk.models import DatasetRecord
from cellondesk.shortlist import write_shortlist


def test_shortlist_cli_includes_coverage_and_omits_raw_metadata(tmp_path, monkeypatch):
    def fake_search(self, query):
        assert query.keyword == "kidney" and query.sources == ("hubmap", "cellxgene")
        assert query.limit == 25
        rec = DatasetRecord(
            source="CELLxGENE Discover",
            dataset_id="one",
            title=' =formula,"quoted"',
            status="Published",
            asset_status="advertised",
            reported_cell_count=0,
            raw={
                "assets": [
                    {
                        "filetype": "H5AD",
                        "filesize": 50,
                        "url": "https://example.org/data.h5ad?temporary=true",
                    }
                ],
                "collection_doi": "10.000/example",
                "citation": "dataset citation",
            },
            provenance={
                "search": {
                    "coverage_complete": True,
                    "display_limited": True,
                    "query": {"keyword": query.keyword},
                    "warnings": ["limit warning"],
                }
            },
        )
        return [
            SourceOutcome("hubmap", error="offline"),
            SourceOutcome(
                "cellxgene", records=[rec], stats=SearchStats(matched=125, truncated=True)
            ),
        ]

    monkeypatch.setattr(DiscoveryService, "search", fake_search)
    out = tmp_path / "results.csv"
    result = CliRunner().invoke(
        app,
        [
            "discover",
            "kidney",
            "--limit",
            "25",
            "--source",
            "hubmap",
            "--source",
            "cellxgene",
            "--csv",
            str(out),
            "--html",
            str(tmp_path / "saved.html"),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "offline" in result.output and "display limited" in result.output
    html = (tmp_path / "saved.html").read_text(encoding="utf-8")
    assert "temporary" not in html and "limit warning" in html
    assert "temporary" not in out.read_text(encoding="utf-8-sig")
    with out.open(encoding="utf-8-sig", newline="") as stream:
        (row,) = csv.DictReader(stream)
    assert row["title"] == chr(39) + ' =formula,"quoted"'
    assert row["smallest_listed_h5ad_bytes"] == "50"
    assert row["reported_observations"] == "0"
    assert row["display_limited"] == row["coverage_complete"] == "True"
    assert json.loads(row["query_json"])["keyword"] == "kidney"
    assert row["file_status"] == "advertised"
    assert row["doi"] == "10.000/example" and row["citation"] == "dataset citation"


def test_discover_empty_query_or_failed_search_preserves_destination(tmp_path, monkeypatch):
    out = tmp_path / "results.csv"
    out.write_bytes(b"original")
    args = ["discover", "--csv", str(out)]
    assert CliRunner().invoke(app, args).exit_code != 0
    monkeypatch.setattr(
        DiscoveryService, "search", lambda *_: [SourceOutcome("ucsc", error="timeout")]
    )
    assert CliRunner().invoke(app, [*args, "kidney"]).exit_code != 0
    assert out.read_bytes() == b"original"
    with pytest.raises(ValueError, match=".csv"):
        write_shortlist([], tmp_path / "results.h5ad")


def test_complete_catalog_uses_only_public_metadata_and_keeps_previous_on_failure(
    tmp_path, monkeypatch
):
    import httpx
    from discovery_fixtures import CELLXGENE

    from cellondesk.sources import cellxgene_discover as cxg

    items = [dict(CELLXGENE[0], dataset_id=str(i)) for i in range(502)]
    items.extend([dict(CELLXGENE[0], tombstone=True), dict(CELLXGENE[1], visibility="PRIVATE")])
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json=items)

    factory = cxg.CellxGeneDiscoverClient
    monkeypatch.setattr(
        cxg,
        "CellxGeneDiscoverClient",
        lambda **kw: factory(**kw, transport=httpx.MockTransport(handler)),
    )
    out = tmp_path / "all.html"
    args = ["catalog", "--html", str(out)]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0 and "502 public datasets" in result.output
    assert calls == [cxg.DATASET_INDEX_URL]
    previous = out.read_bytes()
    items.clear()
    result = CliRunner().invoke(app, args)
    assert result.exit_code != 0 and out.read_bytes() == previous
