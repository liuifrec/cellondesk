"""Check the actual offline HTML, including regrouping and the downloaded CSV."""

import csv
import os

import h5py
import numpy as np
import pytest
from h5ad_fixtures import dashboard_fixture
from test_h5ad_browser import browser_page as _browser_page
from test_h5ad_browser import screenshot

from cellondesk import inspect_h5ad
from cellondesk.demo import write_demo
from cellondesk.h5ad_report import write_h5ad_report

pytestmark = pytest.mark.skipif(
    os.getenv("CELLONDESK_BROWSER_TESTS") != "1", reason="Offline Chromium tests are opt-in"
)
browser_page = _browser_page


def download(page, tmp_path):
    with page.expect_download() as info:
        page.locator("#marker-download").click()
    output = tmp_path / "data.csv"
    info.value.save_as(output)
    with output.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def test_real_report_missing_values_alignment_and_csv(browser_page, tmp_path):
    page = browser_page
    path = dashboard_fixture(tmp_path / "source.h5ad")
    with h5py.File(path, "r+") as f:
        f["X"][:, 0] = [3, -2, 5, 0, np.nan, 0, 0, 1, np.inf, np.nan, 1, 1]
        f["obs/sample_id/categories"][0] = '=2+1,"label"'
    result = inspect_h5ad(path, markers="G1, G3, absent")
    page.goto(write_h5ad_report(result, tmp_path / "report.html").as_uri())
    assert page.locator("#markers").is_visible()
    assert "10 / 12" in page.locator("#marker-map-note").inner_text()
    assert "absent" in page.locator("#marker-warnings").inner_text()
    results = download(page, tmp_path)
    assert len(results) == 8
    t = next(r for r in results if r["marker"] == "G1" and r["group_value"] == "T cell")
    assert (t["group_rows"], t["nonzero"], t["finite"], t["missing"]) == ("4", "2", "3", "1")
    assert float(t["fraction_nonzero"]) == pytest.approx(2 / 3)
    assert float(t["mean"]) == pytest.approx(1 / 3)
    empty = next(r for r in results if r["marker"] == "G1" and r["group_value"] == "Missing")
    assert empty["group_missing"] == "false" and empty["mean"] == empty["fraction_nonzero"] == ""
    assert sum(int(r["group_rows"]) for r in results if r["marker"] == "G1") == 12
    assert sum(r["group_missing"] == "true" for r in results) == 2
    page.locator("#marker-group").select_option(label="sample_id")
    assert any(r["group_value"] == chr(39) + '=2+1,"label"' for r in download(page, tmp_path))
    page.locator("#marker-plot thead button").last.click()
    page.locator("#marker-expand").click()
    assert page.locator("#embeddings").is_visible()
    assert "G3" in page.locator("#color-select option:checked").inner_text()
    assert page.locator(".scale-label").all_text_contents() == ["2", "35"]


def test_demo_map_and_mobile_layout(browser_page, tmp_path):
    page = browser_page
    page.goto(write_demo(tmp_path / "demo.html").as_uri())
    assert "Synthetic" in page.title()
    screenshot(page, tmp_path, "marker-demo")
    before = page.locator("#marker-canvas").evaluate("c => c.toDataURL()")
    page.locator("#marker-feature").select_option(label="LYZ")
    assert before != page.locator("#marker-canvas").evaluate("c => c.toDataURL()")
    page.locator("#marker-sort").select_option("mean")
    assert page.locator("#marker-plot tbody tr th").first.inner_text() == "Monocyte"
    page.locator("#marker-group").select_option(label="sample_id")
    assert page.locator("#marker-plot tbody tr").count() == 4
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    screenshot(page, tmp_path, "marker-mobile")


def test_no_coordinates_paging_and_hostile_features(browser_page, tmp_path):
    page = browser_page
    path = dashboard_fixture(tmp_path / "source.h5ad", rows=60)
    with h5py.File(path, "r+") as f:
        del f["obsm"]
        f["var/_index"][0] = "</script><script>window.injected=1</script>"
    result = inspect_h5ad(path, markers="</script><script>window.injected=1</script> G2")
    page.goto(write_h5ad_report(result, tmp_path / "report.html").as_uri())
    assert page.evaluate("window.injected") is None
    assert not page.locator("#marker-map-card").is_visible()
    page.locator("#marker-group").select_option(label="unique_id")
    page.locator("#marker-next").click()
    assert "19–36" in page.locator("#marker-page").inner_text()
    assert len(download(page, tmp_path)) == 120


def test_saved_search_filters_offline_and_omits_untrusted_links(browser_page, tmp_path):
    from cellondesk.models import DatasetRecord
    from cellondesk.shortlist import write_catalog

    page = browser_page
    public = "https://datasets.cellxgene.cziscience.com/3e3cea25-da4a-449f-87d1-b996f002f328.h5ad"
    title = "</script><script>window.injected=1</script>"
    rows = [
        DatasetRecord(
            source="CELLxGENE Discover",
            dataset_id=str(n),
            title=label,
            portal_url="https://untrusted.example.org/",
            organism=species,
            dataset_type="Visium" if n == 1 else "Very long assay description " * 10,
            reported_cell_count=n,
            raw={"assets": [{"filetype": "H5AD", "filesize": 512, "url": url}]},
        )
        for n, label, species, url in (
            (1, "Kidney", "mouse", public),
            (2, title, "human", "https://untrusted.example.org/data.h5ad?secret=1"),
        )
    ]
    doc = write_catalog(rows, tmp_path / "catalog.html")
    assert "untrusted.example.org" not in doc.read_text(encoding="utf-8")
    page.goto(doc.as_uri())
    assert page.evaluate("window.injected") is None
    assert page.locator("#body a").count() == 1
    assert page.locator("a.product").get_attribute("href") == public
    page.locator("#sort").select_option("count")
    assert title in page.locator("#body tr").first.inner_text()
    page.locator("#size").select_option("100")
    assert page.locator("#body tr").count() == 1
    page.locator("#species").select_option("human")
    assert "0 of 2" in page.locator("#status").inner_text()
    page.locator("#reset").click()
    assert page.locator("#body tr").count() == 2
    page.locator("#search").fill("visium")
    assert page.locator("#body tr").count() == 1
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_full_catalog_search_and_export_beyond_first_batch(browser_page, tmp_path):
    from cellondesk.models import DatasetRecord
    from cellondesk.shortlist import write_catalog

    page = browser_page
    entries = [
        DatasetRecord(
            source="CELLxGENE Discover",
            dataset_id=str(i),
            title="=formula" if i == 250 else f"Study {i}",
            raw={
                "assay": [{"label": "Visium"}, {"label": "Other"}],
                "cell_type": [{"label": "Podocyte" if i == 250 else "T cell"}],
                "disease": [{"label": "Normal"}],
            },
        )
        for i in range(251)
    ]
    page.goto(write_catalog(entries, tmp_path / "all.html").as_uri())
    page.locator("#assay").select_option("Visium")
    assert page.locator("#body tr").count() == 250
    with page.expect_download() as info:
        page.locator("#download").click()
    path = tmp_path / "export.csv"
    info.value.save_as(path)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        exported = list(csv.DictReader(stream))
    assert len(exported) == 251
    assert exported[-1]["title"] == "'=formula" and exported[-1]["disease"] == "Normal"
    page.locator("#more").click()
    assert page.locator("#body tr").count() == 251
    page.locator("#search").fill("podocyte")
    assert page.locator("#body tr").count() == 1 and page.locator("#more").is_hidden()
