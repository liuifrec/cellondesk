"""Offline synthetic first run and an opt-in, versioned public kidney example."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from .assets import DownloadCancelled, download_asset
from .h5ad_compat import inspect_h5ad
from .h5ad_report import render_h5ad_report
from .inspection import _require_data_dependencies
from .models import DataAsset

MARKERS = "CD3D CD8A MS4A1 CD79A LYZ S100A8 NKG7 GNLY"


def _fixture(path: Path) -> None:
    h5py, np = _require_data_dependencies()
    rng = np.random.default_rng(42)
    groups = np.repeat(np.arange(5), [310, 260, 245, 215, 170])
    rates = np.array(
        [
            [3, 0.03, 0, 0, 0, 0, 0.2, 0],
            [2.8, 2.2, 0, 0, 0, 0, 1.5, 0.15],
            [0, 0, 3.5, 2.5, 0, 0, 0, 0],
            [0, 0, 0, 0, 4, 2.4, 0, 0],
            [0, 0.2, 0, 0, 0, 0, 3.8, 3.1],
        ]
    )
    values = rng.poisson(rates[groups] + 0.025)
    centers = np.array([[-3, 1.7], [-1, 0], [2.1, 2.3], [3.5, -1.2], [-2, -2.5]])
    coords = centers[groups] + rng.normal(0, [0.58, 0.46], (len(groups), 2))

    with h5py.File(path, "w") as f:

        def strings(table, key, items):
            table.create_dataset(key, data=np.asarray(items, dtype=h5py.string_dtype()))

        f.attrs.update({"encoding-type": "anndata", "encoding-version": "0.1.0"})
        obs = f.create_group("obs")
        strings(obs, "_index", [f"example-{i}" for i in range(len(groups))])
        labels = ["CD4 T", "CD8 T", "B", "Monocyte", "NK"]
        strings(obs, "cell_type", [labels[i] for i in groups])
        strings(obs, "sample_id", [f"sample-{i}" for i in rng.integers(1, 5, len(groups))])
        obs.create_dataset("panel_total", data=values.sum(axis=1))
        var = f.create_group("var")
        strings(var, "_index", MARKERS.split())
        strings(var, "feature_types", ["Gene Expression"] * values.shape[1])
        for table in (obs, var):
            table.attrs.update(
                {
                    "encoding-type": "dataframe",
                    "encoding-version": "0.2.0",
                    "_index": "_index",
                    "column-order": sorted(set(table) - {"_index"}),
                }
            )
        f.create_dataset("X", data=values)
        f.create_group("obsm").create_dataset("X_synthetic", data=coords)

        def encode(_path, node):
            if "encoding-type" in node.attrs:
                return
            if isinstance(node, h5py.Dataset):
                kind = "string-array" if node.dtype.kind == "O" else "array"
                node.attrs.update({"encoding-type": kind, "encoding-version": "0.2.0"})
            else:
                node.attrs.update({"encoding-type": "dict", "encoding-version": "0.1.0"})

        f.visititems(encode)


def write_demo(destination: Path) -> Path:
    destination = Path(destination)
    if destination.suffix.lower() not in {".html", ".htm"}:
        raise ValueError("Choose an HTML file for the demo.")
    with TemporaryDirectory() as directory:
        path = Path(directory) / "synthetic-immune-panel.h5ad"
        _fixture(path)
        result = inspect_h5ad(path, markers=MARKERS)
        result.source_path = "Temporary synthetic example (discarded after inspection)"
        result.warnings.append(
            "Simulated labels, coordinates and values for software demonstration only."
        )
        report = render_h5ad_report(result, title="Synthetic immune panel · demo")
    return _save(destination, report)


KIDNEY_VERSION = "3e3cea25-da4a-449f-87d1-b996f002f328"
KIDNEY_SHA256 = "7322d8c64d75c0603191e6af3fa0d6740ad6ad5b7e94402a5c2f4b442ead5451"
KIDNEY_ASSET = DataAsset(
    source="CELLxGENE Discover",
    dataset_id="4eb29386-de81-452f-b3c0-e00844e8c7fd",
    name="Puck_191112_05.h5ad",
    download_url=f"https://datasets.cellxgene.cziscience.com/{KIDNEY_VERSION}.h5ad",
    size_bytes=4_396_687,
    is_h5ad=True,
)
KIDNEY_MARKERS = "Lrp2 Slc12a1 Slc12a3 Aqp2 Podxl Pecam1 Ptprc Krt8"


def write_kidney_demo(destination: Path, *, progress=None, cancelled=None) -> Path:
    """Download one public Slide-seqV2 file only on request. Never replace a mismatched input."""
    destination = Path(destination)
    if destination.suffix.lower() not in {".html", ".htm"}:
        raise ValueError("Choose an HTML file for the kidney example.")
    with TemporaryDirectory() as directory:
        path = Path(directory) / KIDNEY_ASSET.name
        download_asset(KIDNEY_ASSET, path, progress=progress, cancelled=cancelled)
        digest = sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                digest.update(chunk)
        if digest.hexdigest() != KIDNEY_SHA256:
            raise ValueError(
                "The downloaded kidney example failed its checksum. No report written."
            )
        result = inspect_h5ad(path, markers=KIDNEY_MARKERS, annotation="author_cell_type")
        result.source_path = f"{KIDNEY_ASSET.download_url} (verified SHA-256 {KIDNEY_SHA256})"
        report = render_h5ad_report(result, title="Mouse kidney · Slide-seqV2")
        if cancelled and cancelled():
            raise DownloadCancelled()
    return _save(destination, report)


def _save(destination: Path, report: str) -> Path:
    with NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        tmp.write_text(report, encoding="utf-8")
        tmp.replace(destination)
    finally:
        tmp.unlink(missing_ok=True)
    return destination
