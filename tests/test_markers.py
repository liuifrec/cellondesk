"""Independent matrix expectations including legacy and partially missing inputs."""

import json
from pathlib import Path

import h5py
import numpy as np
import pytest
from h5ad_fixtures import categorical, dashboard_fixture, strings
from typer.testing import CliRunner

from cellondesk import inspect_h5ad, markers
from cellondesk.cli import app
from cellondesk.demo import write_demo
from cellondesk.h5ad_report import render_h5ad_report
from cellondesk.scientific_formats import inspect_scientific


@pytest.mark.parametrize("layout", ["modern", "compound", "legacy"])
@pytest.mark.parametrize("matrix", ["dense", "csr", "csc"])
def test_marker_panel_original_rows_and_feature_order(tmp_path, layout, matrix):
    path = dashboard_fixture(tmp_path / "example.h5ad", layout=layout, matrix=matrix)
    original = path.read_bytes()
    result = inspect_scientific(path, markers="g3, G1, G1, G2, missing", max_points=7)
    panel = result.marker_panel
    assert panel.row_indices == result.embedding_metadata.row_indices == [0, 1, 3, 5, 7, 9, 11]
    assert 3 not in result.embeddings[0].row_indices
    assert panel.matrix_source == "X"
    assert [f.label for f in panel.features] == ["G3", "G1", "G2"]
    assert "ignoring case" in panel.warnings[0] and "missing" in panel.warnings[1]
    for f, column in zip(panel.features, (2, 0, 1), strict=True):
        assert f.index == column
        expected = [
            r * 3 + column if matrix == "dense" else (r % 4 if r % 3 == column else 0)
            for r in panel.row_indices
        ]
        assert f.values == expected
    assert path.read_bytes() == original


@pytest.mark.parametrize("legacy", [False, True])
def test_marker_layer_ambiguity_nonfinite_and_aliases(tmp_path, legacy):
    path = dashboard_fixture(tmp_path / "features.h5ad")
    with h5py.File(path, "r+") as f:
        categorical(f["var"], "feature_name", [0, 1, 1], ["Pax", "Dup"], legacy=legacy)
        strings(f["var"], "gene_ids", ["a", "b", "c"])
        f["layers/counts"] = np.full((12, 3), -5.0)
        f["layers/counts"][1, 0] = np.inf
    panel = inspect_h5ad(path, markers="Pax;Dup,a,b", layer="counts").marker_panel
    assert panel.matrix_source == "layers/counts"
    assert panel.features[0].field == "feature_name"
    assert panel.features[0].values == [-5.0, None] + [-5.0] * 10
    assert [f.index for f in panel.features] == [0, 1]
    assert any("ambiguous" in warning for warning in panel.warnings)
    assert any("Shown once" in warning for warning in panel.warnings)
    with pytest.raises(ValueError, match="ambiguous"):
        inspect_h5ad(path, markers="Dup")


def test_panel_exact_case_and_bounded_row_join(tmp_path, monkeypatch):
    path = dashboard_fixture(tmp_path / "example.h5ad")
    with h5py.File(path, "r+") as f:
        strings(f["var"], "symbol", ["Ab", "AB", "Cd"])
    monkeypatch.setattr(markers, "MAX_ROWS", 4)
    panel = inspect_h5ad(path, markers="Ab AB ab", max_points=7).marker_panel
    assert panel.row_indices == [0, 3, 7, 11]
    assert [f.index for f in panel.features] == [0, 1]
    assert any("ambiguous" in note for note in panel.warnings)
    assert panel.features[1].values == [1, 10, 22, 34]


@pytest.mark.parametrize("encoding", ["csr", "csc"])
def test_duplicates_accumulated_and_scan_limit_honored(tmp_path, monkeypatch, encoding):
    path = dashboard_fixture(tmp_path / "duplicates.h5ad", matrix=encoding)
    with h5py.File(path, "r+") as f:
        x = f["X"]
        x["indices"][:2] = [0, 0]
        x["data"][:2] = [-1, 3]
        if encoding == "csr":
            x["indptr"][1] = 2
    assert inspect_h5ad(path, markers="G1").marker_panel.features[0].values[0] == 2
    monkeypatch.setattr(markers, "MAX_ENTRIES", 1)
    with pytest.raises(ValueError, match="no partial"):
        inspect_h5ad(path, markers="G1")


def test_panel_invalid_requests_never_substitute_another_matrix(tmp_path):
    path = dashboard_fixture(tmp_path / "errors.h5ad")
    with h5py.File(path, "r+") as f:
        f["layers/small"] = np.zeros((4, 3))
    for names, layer, message in [
        ("G1", "small", "shape"),
        ("G1", "absent", "not found"),
        ("unknown", None, "No unambiguous"),
        (None, "counts", "marker panel"),
        (" ".join(str(n) for n in range(25)), None, "24"),
    ]:
        with pytest.raises(ValueError, match=message):
            inspect_h5ad(path, markers=names, layer=layer)
    with pytest.raises(ValueError, match="H5AD input"):
        inspect_scientific(Path("example.h5mu"), markers="G1")
    assert 'id="tab-markers"' not in render_h5ad_report(inspect_h5ad(path))


def test_marker_cli_and_demo_preserve_data(tmp_path):
    path = dashboard_fixture(tmp_path / "cli.h5ad")
    original = path.read_bytes()
    report = tmp_path / "report.html"
    data = tmp_path / "report.json"
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "inspect-h5ad",
            str(path),
            "--markers",
            "G2,G3",
            "--html",
            str(report),
            "--json",
            str(data),
        ],
    )
    assert result.exit_code == 0, result.output
    assert 'id="marker-plot"' in report.read_text(encoding="utf-8")
    assert (
        json.loads(data.read_text(encoding="utf-8"))["marker_panel"]["features"][0]["label"] == "G2"
    )
    assert runner.invoke(app, ["demo", "--html", str(report)]).exit_code == 0
    assert "Synthetic immune panel" in report.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        write_demo(path)
    for option in ("--html", "--json"):
        args = ["preview-gene", str(path), "G1", "--html", str(report)]
        result = runner.invoke(app, [*args, option, str(path)])
        assert result.exit_code != 0
    assert path.read_bytes() == original


def test_assay_hint_citation_and_filtered_features(tmp_path):
    path = dashboard_fixture(tmp_path / "declared.h5ad")
    with h5py.File(path, "r+") as f:
        strings(f["obs"], "assay", ["Slide-seqV2"] * 12)
        f["obs"].attrs["column-order"] = list(f["obs"].attrs["column-order"]) + ["assay"]
        f["var/feature_is_filtered"] = [False, True, False]
        f["uns/citation"] = "Paper </script><script>alert(1)</script>"
    result = inspect_h5ad(path, markers="G2 G1")
    assert [x.label for x in result.marker_panel.features] == ["G1"]
    assert "feature_is_filtered" in result.marker_panel.warnings[0]
    assert result.provenance.source_citation.startswith("Paper")
    assert "Paper </script>" not in render_h5ad_report(result)
    assert ("spatial_transcriptomics", "suggested") in [
        (p.profile, p.state) for p in result.scientific.profiles
    ]
    with pytest.raises(ValueError, match="No usable features"):
        inspect_h5ad(path, markers="G2")


def test_kidney_example_verifies_bytes_before_reading(tmp_path, monkeypatch):
    from cellondesk import demo

    report = tmp_path / "example.html"
    report.write_bytes(b"previous")

    def fake_download(asset, destination, **kwargs):
        assert asset.size_bytes == 4396687
        destination.write_bytes(b"changed bytes")

    monkeypatch.setattr(demo, "download_asset", fake_download)
    result = CliRunner().invoke(app, ["demo", "--kidney", "--html", str(report)])
    assert result.exit_code != 0 and "checksum" in result.output
    assert report.read_bytes() == b"previous"


def test_download_exceeding_declared_size_aborts_early(tmp_path):
    import httpx

    from cellondesk.assets import iter_download
    from cellondesk.models import DataAsset

    target = tmp_path / "big.h5ad"
    asset = DataAsset(
        source="test",
        dataset_id="d",
        name=target.name,
        size_bytes=5,
        download_url="https://example.org/big",
    )
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=b"A" * 200))
    with httpx.Client(transport=transport) as client:
        iterator = iter_download(asset, target, client=client, chunk_size=4)
        assert next(iterator) == (4, 5)
        with pytest.raises(ValueError, match="exceeds"):
            next(iterator)
    assert not list(tmp_path.iterdir())


def test_duplicate_cli_output_preserves_previous_report(tmp_path):
    path = dashboard_fixture(tmp_path / "source.h5ad")
    out = tmp_path / "report.html"
    out.write_bytes(b"previous")
    for command in ("inspect-h5ad", "inspect-scientific", "preview-gene"):
        args = [command, str(path)]
        if command == "preview-gene":
            args.append("G1")
        result = CliRunner().invoke(app, [*args, "--html", str(out), "--json", str(out)])
        assert result.exit_code == 2 and "different files" in result.output
        assert out.read_bytes() == b"previous"
